"""The folders of project images (`.progon/images/<name>/`): what is taken, the refusals, the canonical tree and the
normalized archive."""

import contextlib
import hashlib
import io
import os
import shutil
import stat
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from progon import cli, images, links, orchestrate, store
from progon.config import Config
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
        self.directory = Path(tempfile.mkdtemp()).resolve()  # the folders' places are named resolved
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
        """The refusal names its folder, the exact place, the code and the rule."""
        with self.assertRaises(ProgonError) as caught:
            images.collect(self.profile, name)
        self.assertEqual(caught.exception.exit_code, EXIT_USAGE)
        self.assertIn("image folder %s: %s: " % (name, path), caught.exception.reason)
        self.assertIn("(image_build_invalid, rule %s)" % rule, caught.exception.reason)
        return caught.exception

    def changed(self, entry):
        """The read of the folder `ci` met `entry` changed: a snapshot failure naming the folder and the entry."""
        with self.assertRaises(ProgonError) as caught:
            images.collect(self.profile, "ci")
        self.assertEqual(caught.exception.stage, "snapshot")
        self.assertTrue(caught.exception.reason.startswith("image folder ci: %s " % entry), caught.exception.reason)


class SelectionTest(Case):
    """One folder: the files it takes, what it may hold and its limits."""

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
        # the bytes of the five files taken, unpacked
        self.assertEqual(folder.unpacked, len("*.log\nsecret.env\n") + len("FROM scratch\n")
                         + len("tracked although ignored") + len("a") + len("u"))

    def test_a_tracked_file_deleted_in_the_working_tree_is_not_taken(self):
        self.write("0gone.txt", "g")  # before the Dockerfile in the folder's order: the files after it are still read
        git(self.repo, "add", "-A")
        (self.folder / "0gone.txt").unlink()
        self.assertEqual(sorted(images.collect(self.profile, "ci").files), ["Dockerfile"])

    def test_a_directory_changed_while_the_folder_is_read(self):
        self.write("d/x.txt", "x")
        real, asked = links.Tree.directory, []

        def directory(tree, parts):
            if tuple(parts) == ("d",):
                asked.append(parts)
                if len(asked) > 1:  # there when its entry was looked at, gone when it is opened for its mode
                    return None
            return real(tree, parts)
        with mock.patch.object(links.Tree, "directory", directory):
            self.changed("d/x.txt")

    def test_a_file_changed_while_the_folder_is_read(self):
        self.write("d/x.txt", "x")
        real = links.Tree.open

        def opened(tree, parts):
            if tuple(parts) == ("d", "x.txt"):
                raise links.Changed("d/x.txt")
            return real(tree, parts)
        with mock.patch.object(links.Tree, "open", opened):
            self.changed("d/x.txt")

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
        self.refused("folder_missing", str(self.folder.parent / "nope"), name="nope")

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

    def test_the_folders_are_in_no_snapshot_beside_a_profile_in_a_directory_with_a_space(self):
        from progon.profile import load_profile
        profile = self.repo / "a b" / ".progon" / "demo.toml"
        profile.parent.mkdir(parents=True)
        profile.write_text(PROFILE % "../..")
        self.write("Dockerfile", "FROM scratch\n", root=profile.parent / "images" / "ci")
        self.write("app.py", "x", root=self.repo)
        git(self.repo, "add", "-A")
        sources = load_profile(profile, "unit").sources
        self.assertEqual([source["reserved"] for source in sources], [["a b/.progon/accepted", "a b/.progon/images"]])
        self.assertNotIn("a b/.progon/images/ci/Dockerfile", snapshot_files(sources))
        self.assertIn("a b/.progon/demo.toml", snapshot_files(sources))

    def test_a_file_read_in_several_chunks_is_sent_and_counted_whole(self):
        self.write("big.bin", "0123456789")
        with mock.patch.object(images, "CHUNK", 4):  # 4 + 4 + 2 bytes
            folder = images.collect(self.profile, "ci")
        self.assertEqual(folder.unpacked, len("FROM scratch\n") + len("0123456789"))
        with tarfile.open(fileobj=io.BytesIO(folder.archive), mode="r:gz") as archive:
            member = archive.getmember("big.bin")
            self.assertEqual((member.size, archive.extractfile(member).read()), (10, b"0123456789"))

    def test_the_content_is_fixed_when_collected(self):
        folder = images.collect(self.profile, "ci")
        tree, archive = folder.tree, folder.archive
        self.write("Dockerfile", "FROM changed\n")
        self.write("new.txt", "n")
        self.assertEqual((folder.tree, folder.archive), (tree, archive))
        self.assertNotEqual(images.collect(self.profile, "ci").tree, tree)


class ContentRuleTest(Case):
    """A breach of a content rule is refused with its rule and path."""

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

    @unittest.skipUnless(hasattr(os, "mkfifo"), "this system makes no fifo")
    def test_a_fifo_in_the_place_of_a_tracked_file(self):
        self.write("pipe", "p")
        git(self.repo, "add", "-A")
        (self.folder / "pipe").unlink()
        os.mkfifo(self.folder / "pipe")
        self.refused("device", "pipe")

    def test_no_dockerfile_at_the_top(self):
        (self.folder / "Dockerfile").rename(self.folder / "Containerfile")
        self.refused("dockerfile_missing", "Dockerfile")

    def test_a_dockerfile_at_its_size_limit_passes_and_one_byte_more_is_refused(self):
        with mock.patch.object(images, "DOCKERFILE_LIMIT", len("FROM scratch\n")):
            self.assertEqual(images.collect(self.profile, "ci").dockerfile, "FROM scratch\n")
        with mock.patch.object(images, "DOCKERFILE_LIMIT", len("FROM scratch\n") - 1):
            self.refused("dockerfile_too_large", "Dockerfile")

    def test_a_dockerfile_that_is_not_utf_8(self):
        (self.folder / "Dockerfile").write_bytes(b"FROM scratch\n\xff")
        self.refused("dockerfile_syntax", "Dockerfile")

    def test_the_limits_of_one_folder(self):
        self.write("a.txt", "1234")
        self.write("d/x.txt", "x")  # with its directory: four entries
        with mock.patch.object(images, "ENTRY_LIMIT", 1):
            self.refused("member_count_limit", "a.txt")
        with mock.patch.object(images, "ENTRY_LIMIT", 3):  # its directory counts too
            self.refused("member_count_limit", "d/x.txt")
        with mock.patch.object(images, "ENTRY_LIMIT", 4):
            images.collect(self.profile, "ci")
        with mock.patch.object(images, "UNPACKED_LIMIT", len("FROM scratch\n") + len("1234") + len("x")):
            self.assertEqual(images.collect(self.profile, "ci").unpacked, images.UNPACKED_LIMIT)
        with mock.patch.object(images, "UNPACKED_LIMIT", len("FROM scratch\n") + 3):
            self.refused("unpacked_limit", "a.txt")
        with mock.patch.object(images, "TRANSFER_LIMIT", 10):
            self.refused("transfer_limit", str(self.folder))
        with mock.patch.object(images, "TRANSFER_LIMIT", len(images.collect(self.profile, "ci").archive)):
            images.collect(self.profile, "ci")

    def test_the_limits_of_the_folders_of_an_image_together(self):
        self.write("Dockerfile", "FROM\tscratch\n", root=self.folder.parent / "base")
        folders = [images.collect(self.profile, "ci"), images.collect(self.profile, "base")]
        images.check_total(folders)
        for limit, rule, value in (("ENTRY_LIMIT", "member_count_limit", 1),
                                   ("UNPACKED_LIMIT", "unpacked_limit", len("FROM scratch\n")),
                                   ("TRANSFER_LIMIT", "transfer_limit", folders[0].bytes)):
            with self.subTest(rule=rule), mock.patch.object(images, limit, value):
                with self.assertRaises(ProgonError) as caught:
                    images.check_total(folders)
                # the folder at which the sum passes the limit, and its path
                self.assertIn("image folder base: %s: " % folders[1].path, caught.exception.reason)
                self.assertIn("(image_build_invalid, rule %s)" % rule, caught.exception.reason)


class TreeTest(Case):
    """The canonical tree of protocol §5 "Image folders": the same content gives the same tree."""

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

    def test_a_name_that_is_not_utf_8_is_recorded_by_its_bytes(self):
        directory = self.folder / os.fsdecode(b"d\xe9")
        try:
            self.write(os.fsdecode(b"d\xe9") + "/" + os.fsdecode(b"f\xe9.txt"), "f\n")
        except (OSError, UnicodeError):
            self.skipTest("this filesystem takes no name that is not UTF-8")
        if sorted(os.listdir(os.fsencode(self.folder))) != [b"Dockerfile", b"d\xe9"] \
                or os.listdir(os.fsencode(directory)) != [b"f\xe9.txt"]:
            self.skipTest("this filesystem changes a name that is not UTF-8")
        os.chmod(directory, 0o750)
        dockerfile = hashlib.sha256(b"FROM scratch\n").hexdigest()
        text = hashlib.sha256(b"f\n").hexdigest()
        records = (b"Dockerfile\x000644\x00" + dockerfile.encode() + b"\x00"
                   + b"d\xe9/\x000750\x00"
                   + b"d\xe9/f\xe9.txt\x000644\x00" + text.encode() + b"\x00")
        self.assertEqual(images.collect(self.profile, "ci").tree, "sha256:" + hashlib.sha256(records).hexdigest())

    def test_each_directory_on_a_deep_path_is_sent_with_its_own_mode(self):
        self.write("a/b/c.txt", "c\n")
        os.chmod(self.folder / "a" / "b", 0o750)
        os.chmod(self.folder / "a", 0o711)
        folder = images.collect(self.profile, "ci")
        self.assertEqual({name: (member.isdir(), member.mode) for name, member in members(folder).items()},
                         {"Dockerfile": (False, 0o644), "a": (True, 0o711), "a/b": (True, 0o750),
                          "a/b/c.txt": (False, 0o644)})
        dockerfile = hashlib.sha256(b"FROM scratch\n").hexdigest()
        text = hashlib.sha256(b"c\n").hexdigest()
        records = (b"Dockerfile\x000644\x00" + dockerfile.encode() + b"\x00"
                   + b"a/\x000711\x00" + b"a/b/\x000750\x00"
                   + b"a/b/c.txt\x000644\x00" + text.encode() + b"\x00")
        self.assertEqual(folder.tree, "sha256:" + hashlib.sha256(records).hexdigest())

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



BUILD_PROFILE = """\
schema = 1
root = ".."
[defaults]
adapter = "go"
cpu = 1
memory_mib = 1024
timeout_seconds = 900
test_timeout_seconds = 300
[kind.unit]
image_build = "ci"
image_build_timeout_seconds = 600
"""


class Resolved(Case):
    def setUp(self):
        super().setUp()
        self.profile.write_text(BUILD_PROFILE)
        self.write("go.mod", "module example.com/demo\n", root=self.repo)
        self.config = Config([], None, None, "agent", self.directory / "home", [], None, "environment")

    def resolve(self):
        options, narrowing = cli._parse_run_args(["--profile", str(self.profile)])
        with contextlib.redirect_stdout(io.StringIO()):
            return cli._resolve(self.config, "demo", "unit", options, narrowing)


class FixationTest(Resolved):
    """The folders are read once before any VM; the run in front, in the background and every part of
    a group take that one content, and the sources' snapshot has none of it."""

    def dockerfile_in(self, directory, tree):
        with tarfile.open(images.archive_path(directory, tree), mode="r:gz") as archive:
            return archive.extractfile("Dockerfile").read()

    def test_a_change_after_the_folders_are_fixed_reaches_no_run_nor_part(self):
        profile, adapter, selection, _ = self.resolve()
        fixed = profile.image_description.folders["ci"].tree
        self.write("Dockerfile", "FROM changed\n")  # after the fixation: no run of this command sees it
        self.write("added.txt", "a")
        in_front = orchestrate.prepare(self.config, profile, adapter, selection, {})
        behind = orchestrate.prepare(self.config, profile, adapter, selection, {"background": True})
        group = {"id": "demo-unit-g1", "parts": 2}
        (self.config.groups_dir / group["id"]).mkdir(parents=True)
        parts = [orchestrate.prepare(self.config, profile, adapter, selection, {"background": True},
                                     run_id="demo-unit-g1-p%d" % number, group=dict(group, part=number))
                 for number in (1, 2)]
        plans = [store.read_json(run_dir / "plan.json")["images"] for run_dir in [in_front, behind] + parts]
        for plan in plans:
            self.assertEqual((plan["final"], plan["timeout_seconds"]), ("ci", 600))
            sent = os.path.getsize(images.archive_path(plan["dir"], fixed))
            self.assertEqual(plan["folders"], [{"name": "ci", "tree": fixed, "bytes": sent, "entries": 1}])
            self.assertEqual(self.dockerfile_in(plan["dir"], fixed), b"FROM scratch\n")
            self.assertEqual(stat.S_IMODE(os.stat(plan["dir"]).st_mode), 0o700)  # the folders are the run owner's
        self.assertEqual([plan["dir"] for plan in plans],
                         [str(in_front / "images"), str(behind / "images")]
                         + [str(self.config.groups_dir / group["id"] / "images")] * 2)
        for run_dir in parts:
            self.assertFalse((run_dir / "images").exists())  # the parts share the group's one copy
        for run_dir in [in_front, behind] + parts:
            self.assertFalse((run_dir / "src" / ".progon" / "images").exists())
            self.assertTrue((run_dir / "src" / "go.mod").is_file())


class ConfiguredNetrcTest(Resolved):
    """`check` and a run refuse the configured netrc in an image folder under any name, before any VM."""

    def test_the_configured_netrc_in_the_folder_is_refused(self):
        netrc = self.directory / "netrc"
        netrc.write_text("machine example.invalid password p\n")
        os.link(netrc, self.folder / "auth")
        self.config = Config([], None, None, "agent", self.directory / "home", [], None, "environment",
                             netrc_file=str(netrc))
        with self.assertRaises(ProgonError) as caught:
            self.resolve()
        self.assertEqual(caught.exception.exit_code, EXIT_USAGE)
        self.assertIn("run.netrc_file", caught.exception.reason)
        self.assertIn("auth", caught.exception.reason)


class ChainTotalTest(Resolved):
    """The limits hold for all the folders of the image together, each counted once."""

    def setUp(self):
        super().setUp()
        self.write("Dockerfile", "FROM progon.local/a\nCOPY --from=progon.local/b /x /y\n")
        for name in ("a", "b"):
            self.write("Dockerfile", "FROM progon.local/base\n", root=self.folder.parent / name)
        self.write("Dockerfile", "FROM scratch\n", root=self.folder.parent / "base")

    def describe(self):
        return images.describe(self.profile, "ci", 600)

    def test_a_folder_two_others_name_is_counted_once(self):
        description = self.describe()
        self.assertEqual(list(description.folders), ["ci", "a", "base", "b"])
        self.assertEqual(sum(folder.entries for folder in description.folders.values()), 4)

    def test_only_folders_reached_from_the_final_stage_or_a_known_trigger_are_sent(self):
        self.write("Dockerfile", "FROM progon.local/absent AS unused\n"
                   "FROM scratch AS tools\nCOPY --from=progon.local/a /tool /tool\n"
                   "FROM scratch AS parent\nONBUILD COPY --from=tools /tool /tool\n"
                   "FROM parent\nCOPY --from=progon.local/b /data /data\n")
        with mock.patch.object(images, "FOLDERS_LIMIT", 4):
            self.assertEqual({folder["name"] for folder in self.describe().document()["folders"]},
                             {"ci", "a", "b", "base"})

    def test_a_stage_that_an_unknown_trigger_could_reach_still_has_its_folders_sent(self):
        self.write("Dockerfile", "FROM progon.local/a AS tools\nFROM alpine\n")
        self.assertEqual(list(self.describe().folders), ["ci", "a", "base"])

    def test_at_the_folder_count_it_passes_and_one_folder_more_is_refused(self):
        with mock.patch.object(images, "FOLDERS_LIMIT", 4):
            self.describe()
        with mock.patch.object(images, "FOLDERS_LIMIT", 3), self.assertRaises(ProgonError) as caught:
            self.describe()
        self.assertEqual(caught.exception.exit_code, EXIT_USAGE)
        self.assertIn("image folder ci: b: ", caught.exception.reason)  # the final folder, at the folder past it
        self.assertIn("(image_build_invalid, rule folder_count_limit)", caught.exception.reason)

    def test_the_netrc_is_refused_in_a_neighbour_folder(self):
        netrc = self.directory / "netrc"
        netrc.write_text("machine example.invalid password p\n")
        os.link(netrc, self.folder.parent / "base" / "auth")
        with self.assertRaises(ProgonError) as caught:
            images.describe(self.profile, "ci", 600, Secret(str(netrc), "run.netrc_file"))
        self.assertEqual(caught.exception.exit_code, EXIT_USAGE)
        self.assertIn("run.netrc_file", caught.exception.reason)
        self.assertIn("auth", caught.exception.reason)

    def test_at_the_limit_it_passes_and_one_more_is_refused_by_check_and_run_alike(self):
        with mock.patch.object(images, "ENTRY_LIMIT", 3):
            self.describe()
            self.resolve()
            self.write("more.txt", "m", root=self.folder.parent / "base")
            for attempt in (self.describe, self.resolve):
                with self.subTest(attempt=attempt.__name__), self.assertRaises(ProgonError) as caught:
                    attempt()
                self.assertEqual(caught.exception.exit_code, EXIT_USAGE)
                self.assertIn("rule member_count_limit", caught.exception.reason)

    def test_each_folder_below_the_limit_the_sum_above_it_is_refused(self):
        folders = self.describe().folders
        distinct = [folders[name] for name in ("ci", "a", "base")]
        size = sum(folder.unpacked for folder in distinct)
        with mock.patch.object(images, "UNPACKED_LIMIT", size):
            self.describe()
        with mock.patch.object(images, "UNPACKED_LIMIT", size - 1):
            with self.assertRaises(ProgonError) as caught:
                self.describe()
            self.assertIn("rule unpacked_limit", caught.exception.reason)
        sent = sum(folder.bytes for folder in distinct)
        with mock.patch.object(images, "TRANSFER_LIMIT", sent - 1):
            with self.assertRaises(ProgonError) as caught:
                self.describe()
            self.assertIn("rule transfer_limit", caught.exception.reason)

if __name__ == "__main__":
    unittest.main()
