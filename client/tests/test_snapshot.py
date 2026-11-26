"""Source snapshot from real git working trees."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from progon.errors import ProgonError
from progon.snapshot import build_snapshot


def git(repo, *args):
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                   check=True, capture_output=True)


def files_under(root):
    return sorted(str(p.relative_to(root)) for p in Path(root).rglob("*") if p.is_file())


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

    def test_subdirectory_of_a_repository(self):
        repo = self.make_repo("mono", {"top.txt": "t", "svc/main.go": "m", "svc/sub/x.go": "x"})
        meta = build_snapshot([{"repo": repo / "svc", "dest": ".", "exclude": []}], self.directory / "snap", 10)
        self.assertEqual(files_under(self.directory / "snap"), ["main.go", "sub/x.go"])
        (repo / "top.txt").write_text("changed outside the source")
        meta = build_snapshot([{"repo": repo / "svc", "dest": ".", "exclude": []}], self.directory / "snap2", 10)
        self.assertFalse(meta["repositories"][0]["dirty"])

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

    def test_symlink_is_refused(self):
        repo = self.make_repo("one", {"a.txt": "a"})
        os.symlink("a.txt", repo / "link")
        git(repo, "add", "link")
        with self.assertRaises(ProgonError):
            build_snapshot([{"repo": repo, "dest": ".", "exclude": []}], self.directory / "snap", 10)


if __name__ == "__main__":
    unittest.main()
