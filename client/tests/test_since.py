"""`--since`: change sets from real git repositories, and the base rebuilt in a runner-like tree."""

import os
import shlex
import shutil
import signal
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from progon import since
from progon.adapters.base import Adapter
from progon.errors import ProgonError, UsageError
from progon.script import SCRIPT_DIR, SINCE_PATCH, STAGE_FAILED_EXIT, STAGE_STOPPED, Paths, generate
from progon.snapshot import build_snapshot, secret_of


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

    def test_an_equivalent_root_destination_supports_default_and_explicit_diff(self):
        profile = Profile(self.repo)
        profile.sources[0]["dest"] = "./"
        profile.options = {}
        with self.subTest("implicit base"):
            self.assertEqual(since.default_ref(profile), "main")
        with self.subTest("explicit base"):
            self.assertEqual(since.compute(profile, "main")["changes"],
                             {"a.txt": [[2, 2], [5, 5]], "new.txt": [[1, 2]]})

    def test_a_link_outside_on_either_side_is_refused_before_anything_is_selected(self):
        os.symlink("../outside", self.repo / "was-out")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "an outside link at the base")
        base = git(self.repo, "rev-parse", "HEAD").strip()
        os.unlink(self.repo / "was-out")  # gone from the working tree; the base side would make it again
        with self.assertRaises(ProgonError) as caught:
            since.compute(Profile(self.repo), base)
        self.assertEqual((caught.exception.stage, caught.exception.exit_code), ("config", 64))
        self.assertIn("was-out -> ../outside", str(caught.exception))
        git(self.repo, "rm", "-q", "--cached", "was-out")
        git(self.repo, "commit", "-qm", "gone")
        base = git(self.repo, "rev-parse", "HEAD").strip()
        os.symlink("/etc/hostname", self.repo / "now-out")  # new, untracked, no netrc configured
        with self.assertRaises(ProgonError) as caught:
            since.compute(Profile(self.repo), base)
        self.assertIn("now-out -> /etc/hostname", str(caught.exception))

    def commit_links(self, links, files=()):
        for name in files:
            (self.repo / name).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / name).write_text("f\n")
        for name, target in links.items():
            (self.repo / name).parent.mkdir(parents=True, exist_ok=True)
            os.symlink(target, self.repo / name)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "links")
        return git(self.repo, "rev-parse", "HEAD").strip()

    def relink(self, name, target):
        os.unlink(self.repo / name)
        os.symlink(target, self.repo / name)

    def test_a_new_link_to_a_directory_a_file_or_nothing_goes_as_a_link_of_one_line(self):
        base = self.commit_links({}, files=["sub/x.txt"])
        os.symlink("sub", self.repo / "dir-link")  # git diff --no-index would go into the directory
        os.symlink("a.txt", self.repo / "file-link")  # a.txt has five lines; the link has one
        os.symlink("no/such/file", self.repo / "dangling")
        result = since.compute(Profile(self.repo), base)
        links = since._patch_links(result["patch"])
        self.assertEqual({n: links[n] for n in ("dir-link", "file-link", "dangling")},
                         {n: since._blob_id(self.repo, text) for n, text in (
                             ("dir-link", "sub"), ("file-link", "a.txt"), ("dangling", "no/such/file"))})
        for name in ("dir-link", "file-link", "dangling"):
            self.assertEqual(result["changes"][name], [[1, 1]], name)

    def test_a_tracked_link_whose_text_has_a_line_break_is_one_line(self):
        base = self.commit_links({"odd": "a.txt"})
        self.relink("odd", "two\nlines")
        self.assertEqual(since.compute(Profile(self.repo), base)["changes"]["odd"], [[1, 1]])

    def test_the_runner_makes_the_links_of_both_sides(self):
        base = self.commit_links({"gone-link": "a.txt", "moved-link": "a.txt"})
        os.unlink(self.repo / "gone-link")
        self.relink("moved-link", "keep.txt")
        os.symlink("keep.txt", self.repo / "new-link")
        result = since.compute(Profile(self.repo), base)
        self.assertEqual(result["changes"]["moved-link"], [[1, 1]])
        self.assertEqual(result["changes"]["new-link"], [[1, 1]])
        code, stages, tree = self.run_runner(ref=base)
        self.assertEqual(code, 0, stages)
        # the working side in the tree, the base side at the tag, links both
        self.assertFalse(os.path.lexists(tree / "gone-link"))
        self.assertEqual(os.readlink(tree / "moved-link"), "keep.txt")
        self.assertEqual(os.readlink(tree / "new-link"), "keep.txt")
        listed = {line.split("\t")[1]: line.split()[0] for line in git(
            tree, "ls-tree", since.BASE_TAG, "--", "gone-link", "moved-link", "new-link").splitlines()}
        self.assertEqual(listed, {"gone-link": "120000", "moved-link": "120000"})
        self.assertEqual(git(tree, "cat-file", "blob", since.BASE_TAG + ":moved-link"), "a.txt")
        self.assertEqual(git(tree, "cat-file", "blob", since.BASE_TAG + ":gone-link"), "a.txt")

    def test_links_whose_texts_hold_line_breaks_go_as_they_are_on_both_sides(self):
        base = self.commit_links({"multi": "a\nb\nc", "ends": "x"})
        self.relink("multi", "a\nB\nc\n")  # one line of three changed, and a line break at the end
        self.relink("ends", "y\n")
        os.symlink("n\n", self.repo / "new-ends")
        result = since.compute(Profile(self.repo), base)  # stable: nothing to refuse
        for name in ("multi", "ends", "new-ends"):
            self.assertEqual(result["changes"][name], [[1, 1]], name)
        code, stages, tree = self.run_runner(ref=base)
        self.assertEqual(code, 0, stages)
        self.assertEqual({n: os.readlink(tree / n) for n in ("multi", "ends", "new-ends")},
                         {"multi": "a\nB\nc\n", "ends": "y\n", "new-ends": "n\n"})
        self.assertEqual(git(tree, "cat-file", "blob", since.BASE_TAG + ":multi"), "a\nb\nc")
        self.assertEqual(git(tree, "cat-file", "blob", since.BASE_TAG + ":ends"), "x")

    def test_a_directory_the_base_has_where_the_working_tree_has_a_link_is_a_directory_there(self):
        # sub/ with sub/u -> .. at the base; esc -> sub/u/../.. leads above the root there (sub/u/.. is the root);
        # the working tree has a new link sub -> other in sub/'s place, and the reverted patch makes sub/ again
        base = self.commit_links({"sub/u": "..", "esc": "sub/u/../.."}, files=["other/x"])
        shutil.rmtree(self.repo / "sub")
        os.symlink("other", self.repo / "sub")
        with self.assertRaises(ProgonError) as caught:
            since.compute(Profile(self.repo), base)
        self.assertEqual((caught.exception.stage, caught.exception.exit_code), ("config", 64))
        self.assertIn("esc -> sub/u/../..", str(caught.exception))

    def test_a_change_of_more_new_files_than_one_argument_list_holds(self):
        # git's argument list is held to 128 KiB (the least Linux allows: a quarter of a 512 KiB stack); 1000 new
        # names of 150 bytes are past it in one call
        import resource
        base = self.commit_links({})
        many = self.repo / "many"
        many.mkdir()
        count = 1000
        for number in range(count):
            (many / ("%04d-" % number + "n" * 140)).write_text("x\n")
        real = subprocess.run

        def small_stack():
            resource.setrlimit(resource.RLIMIT_STACK, (512 * 1024, 512 * 1024))

        def run(argv, *args, **kwargs):
            if argv and argv[0] == "git":
                kwargs.setdefault("preexec_fn", small_stack)
            return real(argv, *args, **kwargs)
        from unittest import mock
        with mock.patch.object(since.subprocess, "run", run):
            result = since.compute(Profile(self.repo), base)
        self.assertEqual(sum(1 for name in result["changes"] if name.startswith("many/")), count)
        self.assertEqual(result["patch"].count(b"diff --git a/many/"), count)

    def test_a_chain_at_the_base_that_leaves_the_tree_is_refused_one_inside_is_not(self):
        # here -> . at the base, so out -> here/../x climbs above the root there; in the working tree here -> sub
        base = self.commit_links({"here": ".", "out": "here/../x"}, files=["sub/x"])
        self.relink("here", "sub")
        with self.assertRaises(ProgonError) as caught:
            since.compute(Profile(self.repo), base)
        self.assertEqual((caught.exception.stage, caught.exception.exit_code), ("config", 64))
        self.assertIn("out -> here/../x", str(caught.exception))
        self.assertIn(base[:12], str(caught.exception))
        # a chain that stays inside at the base
        self.relink("here", ".")
        os.unlink(self.repo / "out")
        base = self.commit_links({"lib": "sub", "via": "lib/x"})
        self.relink("via", "sub/x")
        self.assertEqual(since.compute(Profile(self.repo), base)["changes"]["via"], [[1, 1]])

    def test_a_link_at_the_base_that_names_the_netrc_is_refused(self):
        (self.repo / ".gitignore").write_text("netrc\n")
        (self.repo / "netrc").write_text("machine x login me password p\n")
        base = self.commit_links({"creds": "netrc"})
        os.unlink(self.repo / "creds")  # gone from the working tree; the base side would make it again
        secret = secret_of(str(self.repo / "netrc"), "run.netrc_file")
        with self.assertRaises(ProgonError) as caught:
            since.compute(Profile(self.repo), base, secret)
        self.assertEqual((caught.exception.stage, caught.exception.exit_code), ("config", 64))
        self.assertIn("run.netrc_file", str(caught.exception))
        self.assertIn("creds -> netrc", str(caught.exception))
        since.compute(Profile(self.repo), base)  # no netrc configured: nothing to refuse

    def test_a_link_that_changed_after_it_was_checked_is_not_sent(self):
        from unittest import mock
        base = self.commit_links({})
        os.symlink("a.txt", self.repo / "late")
        with mock.patch.object(since, "check_link", return_value="keep.txt"):  # what was checked is not in the patch
            with self.assertRaises(ProgonError) as caught:
                since.compute(Profile(self.repo), base)
        self.assertEqual(caught.exception.stage, "snapshot")
        self.assertIn("late", str(caught.exception))

    def test_changes_since_the_fork_point(self):
        result = since.compute(Profile(self.repo), "main")
        self.assertEqual(result["base"], git(self.repo, "merge-base", "main", "HEAD").strip())
        self.assertEqual(result["changes"], {"a.txt": [[2, 2], [5, 5]], "new.txt": [[1, 2]]})

    def test_every_line_of_a_new_file_counts_also_without_a_final_line_break(self):
        (self.repo / "tail.txt").write_text("t1\nt2\nt3")  # git numbers `t3` as line 3
        (self.repo / "one.txt").write_text("only")
        changes = since.compute(Profile(self.repo), "main")["changes"]
        self.assertEqual((changes["tail.txt"], changes["one.txt"]), ([[1, 3]], [[1, 1]]))

    def run_runner(self, prepare=(), spoil=None, ref="main"):
        """The runner script of a --since run over a snapshot of the work tree; returns (exit, stages, tree).

        `spoil(tree)` edits the snapshot before the script runs, so the change no longer reverts on it.
        """
        result = since.compute(Profile(self.repo), ref)
        tree = self.root / "tree"
        build_snapshot(Profile(self.repo).sources, tree, 10)
        (tree / SCRIPT_DIR).mkdir()
        (tree / SCRIPT_DIR / SINCE_PATCH).write_bytes(result["patch"])
        if spoil:
            spoil(tree)
        profile = RunnerProfile()
        profile.prepare = list(prepare)
        paths = Paths(repo=str(tree), results=str(self.root / "results"), scratch=str(self.root / "scratch"))
        text = generate(profile, RecordingAdapter(), {"since": {"ref": ref, "needs_patch": True}},
                        "demo-mutation-20260101-000000-abcd", "fake", paths=paths)
        run = subprocess.run(["sh", "-c", text], capture_output=True, text=True, timeout=60)
        stages = [l.split("\t")[:2] for l in (self.root / "results/progon/stages.tsv").read_text().splitlines()]
        return run.returncode, stages, tree

    @unittest.skipUnless(os.path.isdir("/proc/self"), "the stop reads the runner's process group from /proc")
    def test_a_stop_during_a_git_step_of_the_since_stage_acts_at_once(self):
        # A git step that hangs and ignores TERM (a slow `write-tree` on a big tree): the stop does not wait for it.
        result = since.compute(Profile(self.repo), "main")
        tree = self.root / "tree"
        build_snapshot(Profile(self.repo).sources, tree, 10)
        (tree / SCRIPT_DIR).mkdir()
        (tree / SCRIPT_DIR / SINCE_PATCH).write_bytes(result["patch"])
        paths = Paths(repo=str(tree), results=str(self.root / "results"), scratch=str(self.root / "scratch"))
        text = generate(RunnerProfile(), RecordingAdapter(), {"since": {"ref": "main", "needs_patch": True}},
                        "demo-mutation-20260101-000000-abcd", "fake", paths=paths)
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        began = self.root / "began"
        (bin_dir / "git").write_text('#!/bin/sh\ncase " $* " in *" write-tree "*) trap "" TERM; : > %s; '
                                     'while :; do sleep 1; done ;; esac\nexec %s "$@"\n'
                                     % (shlex.quote(str(began)), shutil.which("git")))
        (bin_dir / "git").chmod(0o755)
        env = dict(os.environ, PATH="%s%s%s" % (bin_dir, os.pathsep, os.environ["PATH"]))
        process = subprocess.Popen(["sh", "-c", text], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   start_new_session=True)

        def kill_group():
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait()
        self.addCleanup(kill_group)
        deadline = time.monotonic() + 30
        while not began.exists():
            self.assertIsNone(process.poll(), "the runner ended before write-tree")
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.05)
        stopped = time.monotonic()
        process.send_signal(signal.SIGTERM)
        self.assertEqual(process.wait(timeout=20), 143)
        self.assertLess(time.monotonic() - stopped, 10)
        stages = [l.split("\t")[:3] for l in (self.root / "results/progon/stages.tsv").read_text().splitlines()]
        self.assertEqual(stages[-1], ["since", STAGE_STOPPED, "143"])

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
        """Commit on `work`: calc/calc.go moved to mathx/calc.go with its first line edited."""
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
        # The move's source path belongs to the change set: without it the moved file would count as all new.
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

    def test_a_changed_file_that_is_the_netrc_is_refused_before_its_patch_is_made(self):
        netrc = self.root / "outside.netrc"
        netrc.write_text("machine git.example login me password x\n")
        os.link(netrc, self.repo / "creds.txt")  # a new file of the change: its content would be in the patch
        with self.assertRaises(ProgonError) as caught:
            since.compute(Profile(self.repo), "main", secret_of(str(netrc), "run.netrc_file"))
        self.assertEqual(caught.exception.stage, "config")
        self.assertIn("is the changed file creds.txt of %s (--since sends its patch)" % self.repo,
                      caught.exception.reason)
        self.assertIn("creds.txt", since.compute(Profile(self.repo), "main")["changes"])  # without a netrc: a change

    def test_a_base_version_with_the_netrc_content_is_refused_where_the_patch_is_sent(self):
        # The patch has the base side of a changed file, all of a deleted one: the secret's bytes would travel with
        # it. A tool without `needs_patch` (StrykerJS) gets only line ranges: nothing to refuse there.
        netrc = self.root / "outside.netrc"
        netrc.write_text("machine git.example login me password from-the-base\n")
        secret = secret_of(str(netrc), "run.netrc_file")
        repo = self.root / "other"
        repo.mkdir()
        git(repo, "init", "-q", "-b", "main")
        (repo / "creds.txt").write_bytes(netrc.read_bytes())
        (repo / "edited.txt").write_bytes(netrc.read_bytes())
        (repo / "a.txt").write_text("a\n")
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "base with the netrc content, by mistake")
        git(repo, "checkout", "-qb", "work")
        (repo / "a.txt").write_text("A\n")
        for name, change in (("creds.txt", lambda p: p.unlink()), ("edited.txt", lambda p: p.write_text("clean\n"))):
            with self.subTest(name=name):
                git(repo, "checkout", "-q", "--", ".")
                change(repo / name)
                result = since.compute(Profile(repo), "main", secret)  # line ranges alone carry no bytes
                self.assertIn(b"from-the-base", result["patch"])  # what a tool with needs_patch would get
                with self.assertRaises(ProgonError) as caught:
                    since.refuse_secret_in_patch(Profile(repo), result, secret)
                self.assertEqual(caught.exception.stage, "config")
                self.assertIn("has its content in %s at the base of --since in %s" % (name, repo),
                              caught.exception.reason)

    def test_a_file_name_with_pathspec_magic_selects_only_itself(self):
        # `a*.txt` is a legitimate name; as a pathspec it would also select `abc.txt`, which the profile excludes.
        repo = self.root / "magic"
        repo.mkdir()
        git(repo, "init", "-q", "-b", "main")
        for name in ("a*.txt", "abc.txt", ":x.txt"):
            (repo / name).write_text("base\n")
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "base")
        git(repo, "checkout", "-qb", "work")
        (repo / "a*.txt").write_text("changed\n")
        (repo / ":x.txt").write_text("changed too\n")
        (repo / "abc.txt").write_text("machine git.example login me password excluded\n")
        result = since.compute(Profile(repo, exclude=["abc.txt"]), "main")
        self.assertNotIn(b"excluded", result["patch"])
        self.assertEqual(sorted(result["changes"]), [":x.txt", "a*.txt"])
        self.assertEqual(result["changed"], [":x.txt", "a*.txt"])

    def test_unknown_ref(self):
        with self.assertRaises(UsageError):
            since.compute(Profile(self.repo), "no-such-ref")


CONFIG = "cfg[x]*y"  # the profile's directory: `[` and `*` are characters of its name, not a pattern
REGISTRY = CONFIG + "/accepted/demo.json"
REGISTRY_FILES = (REGISTRY, CONFIG + "/accepted/.lock", CONFIG + "/accepted/demo.json.tmp")


@unittest.skipUnless(shutil.which("git"), "git is not installed in this environment")
class RegistryOutOfTheDiffTest(unittest.TestCase):
    """Row 9: the registry next to a profile in the tree is in no input of `--since`, on every branch of it."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        self.repo = self.root / "repo"
        (self.repo / CONFIG / "accepted").mkdir(parents=True)
        git(self.repo, "init", "-q", "-b", "main")
        (self.repo / "a.txt").write_text("one\ntwo\n")
        (self.repo / CONFIG / "demo.toml").write_text(
            'schema = 1\nroot = ".."\n[defaults]\nadapter = "go"\nimage = "golang:1.27"\n[kind.unit]\n')
        (self.repo / REGISTRY).write_text('{"format": 1, "entries": []}\n')
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "base")
        self.base = git(self.repo, "rev-parse", "HEAD").strip()
        from progon.profile import load_profile
        self.profile = load_profile(self.repo / CONFIG / "demo.toml", "unit")

    def compute(self):
        # the registry as the netrc (while it is there): it is never looked at, so never refused
        secret = secret_of(str(self.repo / REGISTRY), "run.netrc_file")
        result = since.compute(self.profile, self.base, secret)
        since.refuse_secret_in_patch(self.profile, result, secret)
        return result

    def assert_no_registry(self, result):
        for key in ("changes", "deletions", "removed", "renames"):
            for name in REGISTRY_FILES:
                self.assertNotIn(name, result[key], key)
        for key in ("files", "changed"):
            self.assertFalse(set(REGISTRY_FILES) & set(result[key]), key)
        self.assertNotIn(b"accepted", result["patch"])

    def edit_registry(self):
        (self.repo / REGISTRY).write_text('{"format": 1, "entries": [{"id": "r1"}]}\n')
        (self.repo / CONFIG / "accepted" / ".lock").write_text("")
        (self.repo / CONFIG / "accepted" / "demo.json.tmp").write_text("{")

    def test_a_change_of_the_registry_with_a_product_file(self):
        (self.repo / "a.txt").write_text("one\nTWO\n")
        self.edit_registry()
        result = self.compute()
        self.assertEqual((result["changes"], result["files"], result["changed"]),
                         ({"a.txt": [[2, 2]]}, ["a.txt"], ["a.txt"]))
        self.assertIn(b"+TWO", result["patch"])
        self.assert_no_registry(result)

    def test_a_deleted_registry_with_a_deleted_product_file(self):
        (self.repo / "a.txt").unlink()
        (self.repo / REGISTRY).unlink()
        result = self.compute()
        self.assertEqual((result["changed"], result["files"]), (["a.txt"], ["a.txt"]))
        self.assertIn(b"deleted file", result["patch"])
        self.assert_no_registry(result)

    def test_the_registry_alone_changed_or_deleted_is_no_change(self):
        unchanged = self.compute()
        self.assertEqual((unchanged["changes"], unchanged["files"], unchanged["patch"]), ({}, [], b""))
        self.edit_registry()
        self.assertEqual(self.compute(), unchanged)
        (self.repo / REGISTRY).unlink()
        self.assertEqual(self.compute(), unchanged)


if __name__ == "__main__":
    unittest.main()
