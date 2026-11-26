"""`--since`: change sets from real git repositories, and the base rebuilt in a runner-like tree."""

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from progon import since
from progon.adapters.base import Adapter
from progon.errors import UsageError
from progon.script import SCRIPT_DIR, SINCE_PATCH, STAGE_FAILED_EXIT, Paths, generate
from progon.snapshot import build_snapshot


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                          check=True, capture_output=True, text=True).stdout


class Profile:
    def __init__(self, repo, exclude=()):
        self.sources = [{"repo": repo, "dest": ".", "exclude": list(exclude)}]


class RunnerProfile:
    workdir = "."
    cpu = 1
    env = {}
    fixture = []
    prepare = []


class RecordingAdapter(Adapter):
    """A tool that only marks that it ran."""

    name = "fake"

    def test_fragment(self, profile, selection, ctx):
        return 'mkdir -p "%s" && printf ran > "%s/ran" && printf \'0\\n\' > "%s"' % (
            ctx.report_dir, ctx.report_dir, ctx.exit_file)


@unittest.skipUnless(shutil.which("git"), "git is not installed in this environment")
class SinceTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        (self.repo / "a.txt").write_text("one\ntwo\nthree\nfour\n")
        (self.repo / "gone.txt").write_text("bye\n")
        (self.repo / "keep.txt").write_text("as committed\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "base")
        git(self.repo, "checkout", "-qb", "work")
        (self.repo / "a.txt").write_text("one\nTWO\nthree\nfour\nfive\n")
        git(self.repo, "commit", "-qam", "change")
        (self.repo / "gone.txt").unlink()
        (self.repo / "new.txt").write_text("n1\nn2\n")
        # main moves on after the fork; its new file must not count as part of the change.
        git(self.repo, "stash", "-q", "-u")
        git(self.repo, "checkout", "-q", "main")
        (self.repo / "later.txt").write_text("later\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "later on main")
        git(self.repo, "checkout", "-q", "work")
        git(self.repo, "stash", "pop", "-q")

    def test_changes_since_the_fork_point(self):
        result = since.compute(Profile(self.repo), "main")
        self.assertEqual(result["base"], git(self.repo, "merge-base", "main", "HEAD").strip())
        self.assertEqual(result["changes"], {"a.txt": [[2, 2], [5, 5]], "new.txt": [[1, 2]]})

    def run_runner(self, prepare=(), spoil=None):
        """The runner script of a --since run over a snapshot of the work tree; returns (exit, stages, tree).

        `spoil(tree)` edits the snapshot before the script runs, so the change no longer reverts on it.
        """
        result = since.compute(Profile(self.repo), "main")
        tree = self.root / "tree"
        build_snapshot(Profile(self.repo).sources, tree, 10)
        (tree / SCRIPT_DIR).mkdir()
        (tree / SCRIPT_DIR / SINCE_PATCH).write_bytes(result["patch"])
        if spoil:
            spoil(tree)
        profile = RunnerProfile()
        profile.prepare = list(prepare)
        paths = Paths(repo=str(tree), results=str(self.root / "results"), scratch=str(self.root / "scratch"))
        text = generate(profile, RecordingAdapter(), {"since": {"ref": "main", "needs_patch": True}},
                        "demo-mutation-20260101-000000-abcd", "fake", paths=paths)
        run = subprocess.run(["sh", "-c", text], capture_output=True, text=True, timeout=60)
        stages = [l.split("\t")[:2] for l in (self.root / "results/progon/stages.tsv").read_text().splitlines()]
        return run.returncode, stages, tree

    def test_runner_rebuilds_the_base_and_keeps_the_tree(self):
        code, stages, tree = self.run_runner()
        self.assertEqual(code, 0)
        self.assertEqual([s for s, status in stages if status == "ok"], ["since", "since-repo"])
        changed = git(tree, "diff", "--name-only", since.BASE_TAG).split()
        untracked = git(tree, "ls-files", "--others", "--exclude-standard").split()
        # A tool that asks git for the files changed since the tag sees the added file too: nothing is untracked.
        self.assertEqual(sorted(changed), ["a.txt", "gone.txt", "new.txt"])
        self.assertEqual(untracked, [])
        self.assertEqual((tree / "a.txt").read_text(), "one\nTWO\nthree\nfour\nfive\n")
        self.assertFalse((tree / "gone.txt").exists())
        self.assertEqual(git(tree, "show", since.BASE_TAG + ":gone.txt"), "bye\n")

    def test_prepare_edits_are_on_both_sides_and_a_line_of_the_change_it_rewrites_does_not_break_the_base(self):
        # A regression: prepare rewrote a package reference the change had added; reverting the change after
        # prepare failed, the failure was ignored and the tool saw no change at all.
        prepare = ["sed 's/TWO/TWO-prepared/' a.txt > a.tmp && mv a.tmp a.txt",
                   "printf 'rewritten\\n' > keep.txt", "mkdir obj && printf built > obj/out.bin"]
        code, stages, tree = self.run_runner(prepare=prepare)
        self.assertEqual(code, 0)
        self.assertEqual([s for s, status in stages if status == "ok"], ["since", "preparation", "since-repo"])
        self.assertEqual(sorted(git(tree, "diff", "--name-only", since.BASE_TAG).split()),
                         ["a.txt", "gone.txt", "new.txt"])
        self.assertEqual(git(tree, "show", since.BASE_TAG + ":a.txt"), "one\ntwo\nthree\nfour\n")
        self.assertEqual(git(tree, "show", since.BASE_TAG + ":keep.txt"), "rewritten\n")
        self.assertEqual(git(tree, "status", "--porcelain"), "")
        self.assertEqual((tree / "a.txt").read_text(), "one\nTWO-prepared\nthree\nfour\nfive\n")

    def test_a_change_that_does_not_revert_fails_the_since_stage_with_the_git_error(self):
        code, stages, tree = self.run_runner(spoil=lambda tree: (tree / "a.txt").write_text("other\n"))
        self.assertEqual(code, STAGE_FAILED_EXIT)
        self.assertEqual(stages, [["since", "start"], ["since", "fail"]])
        log = (self.root / "results/progon/since.log").read_text().strip().splitlines()
        self.assertIn("patch does not apply", log[-1])
        self.assertFalse((self.root / "results/fake").exists())

    def move_with_an_edit(self):
        """Commit on `work`: calc/calc.go moved to mathx/calc.go with its first line edited (progon-19)."""
        body = "".join("func F%d() int { return %d }\n" % (n, n) for n in range(1, 21))
        git(self.repo, "stash", "-q", "-u")
        (self.repo / "calc").mkdir()
        (self.repo / "calc/calc.go").write_text("package calc\n" + body)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "calc")
        git(self.repo, "tag", "before-move")
        git(self.repo, "mv", "calc", "mathx")
        (self.repo / "mathx/calc.go").write_text("package mathx\n" + body)
        git(self.repo, "commit", "-qam", "move")
        git(self.repo, "stash", "pop", "-q")

    def test_a_moved_file_counts_only_its_edited_lines(self):
        # progon-19: the move's source path was not in the change set, so the moved file counted as all new.
        self.move_with_an_edit()
        result = since.compute(Profile(self.repo), "before-move")
        self.assertEqual(result["changes"]["mathx/calc.go"], [[1, 1]])

    def test_the_base_of_a_moved_file_keeps_it_at_its_old_path(self):
        self.move_with_an_edit()
        tree = self.root / "tree"
        build_snapshot(Profile(self.repo).sources, tree, 10)
        (tree / SCRIPT_DIR).mkdir()
        (tree / SCRIPT_DIR / SINCE_PATCH).write_bytes(since.compute(Profile(self.repo), "before-move")["patch"])
        paths = Paths(repo=str(tree), results=str(self.root / "results"), scratch=str(self.root / "scratch"))
        text = generate(RunnerProfile(), RecordingAdapter(), {"since": {"ref": "before-move", "needs_patch": True}},
                        "demo-mutation-20260101-000000-abcd", "fake", paths=paths)
        self.assertEqual(subprocess.run(["sh", "-c", text], capture_output=True, timeout=60).returncode, 0)
        # What gomutants asks git for: only the edited line of the moved file is new.
        diff = git(tree, "diff", "--unified=0", "--no-color", "--no-ext-diff", "--merge-base", since.BASE_TAG,
                   "--", "calc", "mathx")
        self.assertEqual([l for l in diff.splitlines() if l.startswith(("@@", "rename "))],
                         ["rename from calc/calc.go", "rename to mathx/calc.go", "@@ -1 +1 @@"])

    def test_unknown_ref(self):
        with self.assertRaises(UsageError):
            since.compute(Profile(self.repo), "no-such-ref")


if __name__ == "__main__":
    unittest.main()
