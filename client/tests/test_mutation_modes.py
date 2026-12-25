"""What a mutation run mutates, decided on the command line.

Without targets, `--since` and `--full` a mutation run is the diff to the main branch: the fork point of
`options.since`, else of `origin/HEAD`, `main` or `master`, with the working tree. `--full` mutates the profile's
targets, named targets exactly those, `--since REF` the change since REF. A diff with nothing to mutate is the verdict
`NOT GREEN (nothing to mutate)`, exit 1, before any VM. The projects are the samples of tests/samples in throwaway git
repositories; every command goes through `progon.cli.main`, as a user types it.
"""

import contextlib
import io
import os
import re
import shutil
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

from progon import cli
from progon.cli import main
from progon.config import load_config
from progon.errors import EXIT_TESTS_FAILED, EXIT_USAGE, UsageError
from tests.prepared_runner import OBSERVE_STEP, runner_in, seen_in_prepare

SAMPLES = Path(__file__).parent / "samples"
MODE_RE = re.compile(r"^mutation: the diff since the fork point ([0-9a-f]{12}) of (\S+) \(.*--full", re.M)
NOTHING = "NOT GREEN (nothing to mutate)"

# adapter: (sample, profile lines of the kind, the source file, the text a change replaces in it, its line)
ADAPTERS = {
    "gomutants": ("go-mutation", 'image = "golang:1.27"', "calc/calc.go", "v > hi", 8),
    "stryker-js": ("js-stryker", 'image = "node:22"', "src/numbers.js", "v > hi", 5),
    "stryker-net": ("dotnet-mutation", 'image = "mcr.microsoft.com/dotnet/sdk:10.0"\nworkdir = "Calc.Tests"',
                    "Calc/Numbers.cs", "v > hi", 11),
    "mutmut": ("python-mutation", 'image = "python:3.12"', "calc/core.py", "v > hi", 4),
    "cosmic-ray": ("python-cosmic-ray", 'image = "python:3.12"', "calc/core.py", "v > hi", 4),
}


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                           "-c", "commit.gpgsign=false", *args], check=True, capture_output=True,
                          text=True).stdout.strip()


def edit(path, old, new):
    text = path.read_text()
    assert old in text, (path, old)
    path.write_text(text.replace(old, new, 1))


@unittest.skipUnless(shutil.which("git"), "git is not installed in this environment")
class ModeCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        environment = mock.patch.dict(os.environ, {
            "PROGON_CONFIG": str(self.root / "none.toml"), "PROGON_HOME": str(self.root / "home"),
            "PROGON_OWNER": "agent", "PROGON_VM_HOSTS": "tester@vm.invalid", "PROGON_VM_ROOT": "/srv/progon"})
        environment.start()
        self.addCleanup(environment.stop)
        # No VM may be contacted by anything here: not the run, not the `hello` of the auto-update.
        for target in ("progon.server.SshTransport", "progon.cli.auto_update", "progon.server.local_transport"):
            patcher = mock.patch(target, side_effect=AssertionError("no VM may be contacted"))
            patcher.start()
            self.addCleanup(patcher.stop)
        self.repo = self.root / "repo"

    def sample(self, adapter, options=""):
        """The adapter's sample under git: `main` holds it (commit A, its SHA in self.fork); the profile."""
        sample, kind_lines, _, _, _ = ADAPTERS[adapter]
        shutil.copytree(SAMPLES / sample, self.repo, ignore=shutil.ignore_patterns("__pycache__", "node_modules"))
        git(self.repo, "init", "-q")
        git(self.repo, "symbolic-ref", "HEAD", "refs/heads/main")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "A")
        self.fork = git(self.repo, "rev-parse", "HEAD")
        self.profile = self.root / "demo.toml"
        self.profile.write_text(textwrap.dedent("""\
            schema = 1
            root = "repo"
            [defaults]
            adapter = "go"
            image = "golang:1.27"
            [kind.unit]
            [kind.mutation]
            adapter = "%s"
            %s
            [kind.mutation.options]
            %s
            """) % (adapter, kind_lines.replace("\n", "\n" + " " * 12), options))
        return self.repo

    def feature(self, adapter):
        """Branch `feature` from A with a committed change of the adapter's source line; `main` moves on with a
        change of another file, so the fork point and the end of `main` differ."""
        _, _, source, old, _ = ADAPTERS[adapter]
        git(self.repo, "checkout", "-qb", "feature")
        edit(self.repo / source, old, "hi < v")
        git(self.repo, "commit", "-qam", "feature change")
        git(self.repo, "checkout", "-q", "main")
        (self.repo / "MAIN.md").write_text("only on main\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "M")
        git(self.repo, "checkout", "-q", "feature")

    def main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(list(argv) + ["--profile", str(self.profile)])
        return code, out.getvalue(), err.getvalue()

    def check(self, *args):
        return self.main("check", "demo", "mutation", *args)

    def run_(self, *args):
        return self.main("demo", "mutation", *args)

    def resolve(self, *args):
        options, narrowing = cli._parse_run_args(["--profile", str(self.profile), *args])
        with contextlib.redirect_stdout(io.StringIO()):
            return cli._resolve(load_config(), "demo", "mutation", options, narrowing)

    def runs(self):
        runs = Path(os.environ["PROGON_HOME"]) / "runs"
        return sorted(runs.iterdir()) if runs.exists() else []


class DefaultDiffTest(ModeCase):
    def test_a_run_without_targets_mutates_the_diff_to_the_fork_point_of_main_with_the_working_tree(self):
        self.sample("gomutants")
        self.feature("gomutants")
        (self.repo / "calc" / "extra.go").write_text("package calc\n\nfunc Twice(v int) int {\n\treturn v * 2\n}\n")
        edit(self.repo / "calc" / "calc.go", "if v < 0 {\n\t\treturn -v", "if v <= 0 {\n\t\treturn -v")  # Abs
        git(self.repo, "add", "calc/calc.go")  # staged
        edit(self.repo / "calc" / "calc_test.go", "package calc", "package calc // unstaged")
        profile, adapter, selection, since = self.resolve()
        self.assertEqual((since["ref"], since["base"], since["implicit"]), ("main", self.fork, True))
        # The committed change (line 8, Clamp), the staged one (line 27, Abs), the unstaged test file and the
        # untracked file; nothing of the commit only on main.
        self.assertEqual(since["changes"], {"calc/calc.go": [[8, 8], [27, 27]], "calc/calc_test.go": [[1, 1]],
                                            "calc/extra.go": [[1, 5]]})
        self.assertEqual(selection["since"]["files"], ["calc/calc.go", "calc/extra.go"])
        code, out, _ = self.check()
        self.assertEqual(code, 0)
        self.assertEqual(MODE_RE.search(out).groups(), (self.fork[:12], "main"))

    def test_uncommitted_changes_alone_are_the_diff(self):
        self.sample("gomutants")
        git(self.repo, "checkout", "-qb", "feature")
        edit(self.repo / "calc" / "calc.go", "v > hi", "hi < v")
        _, _, selection, since = self.resolve()
        self.assertEqual((since["base"], since["changes"]), (self.fork, {"calc/calc.go": [[8, 8]]}))

    def test_each_adapter_is_aimed_at_the_changed_lines_of_its_source(self):
        expected = {
            "gomutants": lambda s: (s["targets"], s["since"]["files"]) == (["./..."], ["calc/calc.go"]),
            "stryker-js": lambda s: s["targets"] == ["src/numbers.js:5-5"],
            # line 11 (`if (hi < v)`) of Numbers.cs: characters 167..187 of the file, counted by hand from the sample
            "stryker-net": lambda s: (s["targets"], "needs_patch" in s["since"]) == (["Calc/Numbers.cs{167..187}"],
                                                                                    False),
            "mutmut": lambda s: s["targets"] == ["calc.core.x_clamp__mutmut_*"],
            "cosmic-ray": lambda s: (s["targets"], s["since"]["lines"]) == (["calc/core.py"],
                                                                         {"calc/core.py": [[4, 4]]}),
        }
        for adapter, holds in expected.items():
            with self.subTest(adapter=adapter):
                shutil.rmtree(self.repo, ignore_errors=True)
                self.sample(adapter)
                self.feature(adapter)
                _, _, selection, since = self.resolve()
                self.assertEqual((since["ref"], since["base"]), ("main", self.fork))
                self.assertTrue(holds(selection), selection)


class BaseRefTest(ModeCase):
    def test_the_main_branch_is_origin_head_then_main_then_master(self):
        self.sample("gomutants")
        repo = self.repo
        git(repo, "branch", "master")
        # A remote whose default branch `dev` forked later than main: origin/HEAD -> origin/dev wins.
        git(repo, "checkout", "-qb", "dev")
        (repo / "DEV.md").write_text("dev\n")
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "D")
        dev = git(repo, "rev-parse", "HEAD")
        git(repo, "update-ref", "refs/remotes/origin/dev", dev)
        git(repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/dev")
        git(repo, "checkout", "-qb", "feature")
        edit(repo / "calc" / "calc.go", "v > hi", "hi < v")
        git(repo, "commit", "-qam", "F")
        self.assertEqual(MODE_RE.search(self.check()[1]).groups(), (dev[:12], "origin/dev"))
        git(repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/gone")  # dangling: skipped
        self.assertEqual(MODE_RE.search(self.check()[1]).groups(), (self.fork[:12], "main"))
        git(repo, "symbolic-ref", "-d", "refs/remotes/origin/HEAD")
        git(repo, "branch", "-qD", "main")
        self.assertEqual(MODE_RE.search(self.check()[1]).groups(), (self.fork[:12], "master"))
        git(repo, "branch", "-qD", "master")
        code, out, err = self.check()
        self.assertEqual(code, EXIT_USAGE)
        self.assertIn("--full", err)
        code, out, _ = self.check("--full")
        self.assertEqual(code, 0)
        self.assertIsNone(MODE_RE.search(out))

    def test_a_detached_head_takes_the_diff_too(self):
        self.sample("gomutants")
        self.feature("gomutants")
        git(self.repo, "checkout", "-q", "--detach")
        self.assertEqual(MODE_RE.search(self.check()[1]).groups(), (self.fork[:12], "main"))

    def test_options_since_wins_and_since_wins_over_it_and_neither_falls_back_when_missing(self):
        self.sample("gomutants", 'since = "dev"')
        git(self.repo, "checkout", "-qb", "dev")
        edit(self.repo / "calc" / "calc.go", "v > hi", "hi < v")  # line 8, on dev
        git(self.repo, "commit", "-qam", "D")
        dev = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "checkout", "-qb", "feature")
        edit(self.repo / "calc" / "calc.go", "if v > 0 {", "if 0 < v {")  # line 16 (Sign)
        git(self.repo, "commit", "-qam", "F")
        _, _, _, since = self.resolve()
        self.assertEqual((since["ref"], since["base"], since["changes"]), ("dev", dev, {"calc/calc.go": [[16, 16]]}))
        _, _, _, since = self.resolve("--since", "main")
        self.assertEqual((since["ref"], since["changes"]), ("main", {"calc/calc.go": [[8, 8], [16, 16]]}))
        self.assertFalse(since["implicit"])
        code, _, err = self.check("--since", "nope")
        self.assertEqual(code, EXIT_USAGE)
        self.assertIn("nope", err)  # the ref it names, never replaced by another base
        self.profile.write_text(self.profile.read_text().replace('since = "dev"', 'since = "gone"'))
        code, _, err = self.check()
        self.assertEqual(code, EXIT_USAGE)
        self.assertIn("gone", err)

    def test_a_shallow_clone_without_the_fork_point_is_refused_not_an_empty_diff(self):
        self.sample("gomutants")
        self.feature("gomutants")
        git(self.repo, "checkout", "-q", "main")  # the clone's origin/HEAD is then main, not the branch itself
        clone = self.root / "clone"
        subprocess.run(["git", "clone", "-q", "--depth", "1", "--branch", "feature", "file://%s" % self.repo,
                        str(clone)], check=True, capture_output=True)
        git(clone, "fetch", "-q", "--depth", "1", "origin", "main:main")
        self.profile.write_text(self.profile.read_text().replace('root = "repo"', 'root = "clone"'))
        for command in (self.check, self.run_):
            with self.subTest(command=command.__name__):
                code, out, err = command()
                self.assertEqual(code, EXIT_USAGE)
                self.assertNotIn(NOTHING, out)
                # the ways out the refusal names: more history, another base, or everything
                for way in ("git fetch --unshallow", "--since", "--full"):
                    self.assertIn(way, err)

    def test_options_since_wins_over_origin_head_and_main(self):
        self.sample("gomutants", 'since = "dev"')
        for branch in ("dev", "remote"):
            git(self.repo, "checkout", "-q", "main")
            git(self.repo, "checkout", "-qb", branch)
            (self.repo / (branch + ".md")).write_text(branch + "\n")
            git(self.repo, "add", "-A")
            git(self.repo, "commit", "-qm", branch)
        dev, remote = git(self.repo, "rev-parse", "dev"), git(self.repo, "rev-parse", "remote")
        git(self.repo, "update-ref", "refs/remotes/origin/remote", remote)
        git(self.repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/remote")
        git(self.repo, "checkout", "-q", "dev")
        git(self.repo, "checkout", "-qb", "feature")  # forks from dev at its tip, from origin/remote at A
        edit(self.repo / "calc" / "calc.go", "v > hi", "hi < v")
        self.assertNotEqual(remote, self.fork)
        self.assertEqual(MODE_RE.search(self.check()[1]).groups(), (dev[:12], "dev"))
        self.profile.write_text(self.profile.read_text().replace('since = "dev"\n', ""))
        self.assertEqual(MODE_RE.search(self.check()[1]).groups(), (self.fork[:12], "origin/remote"))

    def test_one_source_not_at_the_root_needs_full(self):
        self.sample("gomutants")
        self.profile.write_text(self.profile.read_text().replace(
            'root = "repo"\n', 'root = "."\n[[source]]\nrepo = "repo"\ndest = "src"\n').replace(
            'adapter = "gomutants"\n', 'adapter = "gomutants"\nworkdir = "src"\n'))
        code, out, _ = self.check()
        self.assertEqual(code, EXIT_USAGE)
        self.assertNotIn(NOTHING, out)
        self.assertEqual(self.check("--full")[0], 0)

    def test_a_profile_of_several_sources_needs_full(self):
        self.sample("gomutants")
        other = self.root / "other"
        other.mkdir()
        (other / "README").write_text("other\n")
        git(other, "init", "-q")
        git(other, "add", "-A")
        git(other, "commit", "-qm", "other")
        self.profile.write_text(self.profile.read_text().replace(
            'root = "repo"\n', 'root = "."\n[[source]]\nrepo = "repo"\ndest = "."\n[[source]]\nrepo = "other"\n'
                               'dest = "other"\n'))
        code, _, err = self.check()
        self.assertEqual(code, EXIT_USAGE)
        self.assertIn("--full", err)
        self.assertEqual(self.check("--full")[0], 0)


class TargetsAndFullTest(ModeCase):
    def setUp(self):
        super().setUp()
        self.sample("gomutants", 'since = "main"')
        self.profile.write_text(self.profile.read_text() + '[kind.mutation.selection]\ndefault = ["./calc"]\n')
        (self.repo / "shape").mkdir()
        (self.repo / "shape" / "shape.go").write_text("package shape\n\nfunc Area(w, h int) int {\n\treturn w * h\n}\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "shape")
        git(self.repo, "checkout", "-qb", "feature")
        edit(self.repo / "calc" / "calc.go", "v > hi", "hi < v")
        git(self.repo, "commit", "-qam", "F")

    def test_a_target_is_mutated_exactly_without_the_diff(self):
        _, _, selection, since = self.resolve("./shape")  # unchanged, while ./calc changed
        self.assertIsNone(since)
        self.assertEqual((selection["targets"], selection.get("since")), (["./shape"], None))
        _, _, selection, since = self.resolve("--full", "./shape")
        self.assertEqual((selection["targets"], since), (["./shape"], None))

    def test_full_mutates_the_profiles_targets_even_without_a_base(self):
        _, _, selection, since = self.resolve("--full")
        self.assertEqual((selection["targets"], since, selection.get("since")), (["./calc"], None, None))
        git(self.repo, "branch", "-qD", "main")  # options.since names a branch that is gone
        self.assertEqual(self.check()[0], EXIT_USAGE)
        self.assertEqual(self.check("--full")[0], 0)

    def test_without_arguments_the_profiles_targets_take_the_diff(self):
        _, _, selection, since = self.resolve()
        self.assertEqual((selection["targets"], since["ref"], selection["since"]["files"]),
                         (["./calc"], "main", ["calc/calc.go"]))

    def test_mode_flags_that_do_not_fit_are_usage_errors_before_the_diff(self):
        git(self.repo, "checkout", "-q", "main")  # a clean tree: nothing to mutate, unless a flag is wrong first
        # The refusal names the flag that does not fit; its wording is not a contract.
        for args, flag in ((["--full", "--since", "main"], "--full"), (["--baseline"], "--baseline"),
                           (["--baseline", "--since", "main"], "--baseline"),
                           (["--full", "--baseline", "./calc"], "--baseline")):
            with self.subTest(args=args):
                code, out, err = self.run_(*args)
                self.assertEqual(code, EXIT_USAGE)
                self.assertIn(flag, err)
                self.assertNotIn(NOTHING, out)
        for flag in ("--full", "--baseline", "--since=main"):
            with self.subTest(test_kind=flag):
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    code = main(["check", "demo", "unit", "--profile", str(self.profile), flag])
                self.assertEqual(code, EXIT_USAGE)
                self.assertIn(flag.split("=")[0], err.getvalue())

    def test_baseline_is_refused_for_a_tool_without_state_and_with_incremental_off(self):
        self.profile.write_text(self.profile.read_text().replace('adapter = "gomutants"', 'adapter = "gomutants"\n'
                                                                                          'incremental = false'))
        code, _, err = self.check("--full", "--baseline")
        self.assertEqual(code, EXIT_USAGE)
        self.assertIn("incremental", err)  # the key that refuses it

    def test_explicit_since_with_targets_keeps_its_meaning(self):
        _, _, selection, since = self.resolve("--since", "main", "./calc", "./shape")
        # gomutants: the targets' packages, with --changed-since; only ./calc has a change.
        self.assertEqual((selection["targets"], selection["since"]["files"]), (["./calc", "./shape"], ["calc/calc.go"]))

    def test_a_change_outside_the_profiles_packages_is_nothing_to_mutate_with_and_without_split(self):
        git(self.repo, "checkout", "-q", "main")
        git(self.repo, "checkout", "-qb", "shape-only")
        edit(self.repo / "shape" / "shape.go", "w * h", "h * w")  # the profile mutates ./calc only
        for args in ([], ["--split", "2"]):
            with self.subTest(args=args):
                code, out, err = self.run_(*args)
                self.assertEqual((code, err), (EXIT_TESTS_FAILED, ""))
                self.assertIn(NOTHING, out.splitlines()[0])
                self.assertEqual(self.runs(), [])

    def test_a_split_below_two_is_a_usage_error_also_on_a_clean_tree(self):
        git(self.repo, "checkout", "-q", "main")
        for command in (self.check, self.run_):
            with self.subTest(command=command.__name__):
                code, out, _ = command("--split", "1")
                self.assertEqual(code, EXIT_USAGE)
                self.assertNotIn(NOTHING, out)

    def test_since_paths_limit_the_patch_a_tool_reads_too(self):
        self.profile.write_text(self.profile.read_text().replace('since = "main"', 'since = "main"\n'
                                                                 'since_paths = ["calc/calc.go"]'))
        (self.repo / "calc" / "more.go").write_text("package calc\n\nfunc More(v int) int {\n\treturn v + 1\n}\n")
        _, _, selection, since = self.resolve()
        self.assertEqual(sorted(since["changes"]), ["calc/calc.go"])
        self.assertIn(b"calc/calc.go", since["patch"])
        self.assertNotIn(b"calc/more.go", since["patch"])  # gomutants --changed-since would see it

    def test_split_of_the_default_diff_takes_only_the_changed_packages(self):
        (self.repo / "util").mkdir()
        (self.repo / "util" / "util.go").write_text("package util\n\nfunc One() int {\n\treturn 1\n}\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "util")
        git(self.repo, "checkout", "-q", "main")
        git(self.repo, "merge", "-q", "--ff-only", "feature")
        git(self.repo, "checkout", "-qb", "next")
        edit(self.repo / "calc" / "calc.go", "if v > 0 {", "if 0 < v {")
        edit(self.repo / "shape" / "shape.go", "w * h", "h * w")
        git(self.repo, "commit", "-qam", "two packages")
        self.profile.write_text(self.profile.read_text().replace('default = ["./calc"]', 'default = ["./..."]'))
        code, out, _ = self.check("--split", "2")
        self.assertEqual(code, 0)
        parts = re.findall(r"^  part \d: (.*)$", out, re.M)
        self.assertEqual(sorted(parts), ["./calc --since main", "./shape --since main"])


class NothingToMutateTest(ModeCase):
    def assert_nothing(self, *args):
        code, out, err = self.run_(*args)
        self.assertEqual((code, err), (EXIT_TESTS_FAILED, ""))
        lines = out.splitlines()
        self.assertEqual(lines[0], "progon demo mutation: " + NOTHING)
        self.assertIn("--full", lines[-1])
        self.assertEqual(self.runs(), [])  # no run was made; no VM asked (setUp)
        code, out, _ = self.check(*args)
        self.assertEqual(code, 0)
        self.assertIn("nothing to mutate", out)
        self.assertIn("--full", out)
        return lines

    def test_a_clean_tree_on_main(self):
        self.sample("gomutants")
        lines = self.assert_nothing()
        self.assertIn(self.fork[:12], lines[1])
        self.assert_nothing("--since", "HEAD")

    def test_a_change_of_no_source_file_for_every_adapter(self):
        for adapter in ADAPTERS:
            with self.subTest(adapter=adapter):
                shutil.rmtree(self.repo, ignore_errors=True)
                self.sample(adapter)
                git(self.repo, "checkout", "-qb", "docs")
                (self.repo / "README.md").write_text("docs only\n")
                git(self.repo, "add", "-A")
                git(self.repo, "commit", "-qm", "docs")
                self.assertIn(adapter, self.assert_nothing()[1])

    def test_a_source_change_outside_since_paths(self):
        self.sample("gomutants", 'since_paths = ["shape/"]')
        git(self.repo, "checkout", "-qb", "feature")
        edit(self.repo / "calc" / "calc.go", "v > hi", "hi < v")
        self.assertIn("since_paths", self.assert_nothing()[1])

    def test_a_link_the_snapshot_refuses_is_refused_before_nothing_to_mutate(self):
        # the change set's only change is a link no mutation tool takes: refused, exit 64, no run, no VM asked
        self.sample("gomutants")
        git(self.repo, "checkout", "-qb", "links")
        os.symlink("../outside", self.repo / "out-link")
        for argv in ((), ("--since", "main")):
            for way in (self.run_, self.check):
                with self.subTest(argv=argv, way=way.__name__):
                    code, out, err = way(*argv)
                    self.assertEqual(code, EXIT_USAGE)
                    self.assertIn("out-link -> ../outside", out + err)
                    self.assertNotIn(NOTHING, out)
                    self.assertEqual(self.runs(), [])
        # with a netrc configured: a link to it under an ignored name
        os.unlink(self.repo / "out-link")
        (self.repo / ".gitignore").write_text("netrc\n")
        git(self.repo, "add", ".gitignore")
        git(self.repo, "commit", "-qm", "ignore")
        (self.repo / "netrc").write_text("machine x login me password p\n")
        os.symlink("netrc", self.repo / "creds")
        with mock.patch.dict(os.environ, {"PROGON_NETRC_FILE": str(self.repo / "netrc")}):
            for way in (self.run_, self.check):
                with self.subTest(way=way.__name__, netrc=True):
                    code, out, err = way("--since", "main")
                    self.assertEqual(code, EXIT_USAGE)
                    self.assertIn("run.netrc_file", out + err)
                    self.assertIn("creds -> netrc", out + err)
                    self.assertEqual(self.runs(), [])

    def test_a_wrong_ref_or_target_keeps_its_usage_error(self):
        self.sample("gomutants")
        for args in (["--since", "nope"], ["./nope"]):
            with self.subTest(args=args):
                code, out, _ = self.run_(*args)
                self.assertEqual(code, EXIT_USAGE)
                self.assertNotIn(NOTHING, out)


class RunThroughTheCommandLineTest(ModeCase):
    """`progon <p> mutation ...` as typed, through the real preparation of the run; only the VM side is replaced."""

    def setUp(self):
        super().setUp()
        self.started = []
        for target, value in (("progon.cli.auto_update", None), ("progon.server.local_transport", object())):
            patcher = mock.patch(target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch("progon.orchestrate.supervise", side_effect=lambda config, run_dir, emit, transport=None:
                             self.started.append(run_dir) or 0)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_plan(self, *args):
        from progon import store
        code, out, err = self.run_(*args)
        self.assertEqual((code, err), (0, ""))
        run_dir = self.started[-1]
        return out, store.read_json(run_dir / "plan.json"), run_dir / "src" / ".progon-run"

    def test_named_go_packages_with_since_do_not_use_old_seconds_per_pattern(self):
        from progon import estimate, model, store

        self.sample("gomutants")
        self.feature("gomutants")
        old = load_config().runs_dir / "old"
        old.mkdir(parents=True)
        store.write_json(old / "plan.json", {"project": "demo", "kind": "mutation",
                                             "work": {"weight": 1, "basis": "since"}})
        report = model.new_report({"seconds": 7200})
        report["mutation"] = {"mutants": [model.new_mutant("1", "f", "m", "Killed", 1)]}
        model.write_report(old / "report.json", report)

        _, implicit, _ = self.run_plan("--since", "main")
        _, named, _ = self.run_plan("--since", "main", "./calc")
        self.assertEqual(estimate.speed(old.parent, "demo", "mutation", implicit["work"]["basis"]), (7200, 1))
        self.assertEqual(estimate.speed(old.parent, "demo", "mutation", named["work"]["basis"]), (None, 0))
        _, changed_lines, _ = self.run_plan("--since", "main", "calc/calc.go:1-10")
        self.assertEqual(estimate.speed(old.parent, "demo", "mutation", changed_lines["work"]["basis"]), (7200, 1))

    def test_named_mutmut_patterns_use_a_distinct_basis_with_file_filters(self):
        self.sample("mutmut")
        self.feature("mutmut")
        git(self.repo, "mv", "calc", "src")
        cfg = self.repo / "setup.cfg"
        cfg.write_text("[mutmut]\n")
        pattern = "core.*"
        _, unfiltered, _ = self.run_plan(pattern)
        self.assertEqual(unfiltered["work"]["basis"], "function-lines")
        for key, value in (("source_paths", "src"), ("paths_to_mutate", "src"),
                           ("only_mutate", "src/core.py"), ("do_not_mutate", "src/other.py")):
            with self.subTest(key=key):
                cfg.write_text("[mutmut]\n%s = %s\n" % (key, value))
                _, filtered, _ = self.run_plan(pattern)
                self.assertEqual(filtered["work"]["basis"], "filtered-function-lines")
                self.assertGreater(filtered["work"]["weight"], 1)
        _, diff, _ = self.run_plan("--since", "main")
        self.assertEqual(diff["work"]["basis"], "since")

    def test_each_mode_reaches_the_run_as_chosen(self):
        self.sample("gomutants")
        self.feature("gomutants")  # line 8 (Clamp) changes; Sign (lines 15-23) does not
        out, plan, tooling = self.run_plan()
        self.assertEqual(MODE_RE.search(out).groups(), (self.fork[:12], "main"))
        self.assertEqual((plan["selection"]["since"]["ref"], plan["selection"]["mode"]), ("main", "diff"))
        self.assertIn(b"calc/calc.go", (tooling / "since.patch").read_bytes())
        out, plan, tooling = self.run_plan("--since", "HEAD~1")
        self.assertIsNone(MODE_RE.search(out))
        self.assertEqual(plan["selection"]["since"]["ref"], "HEAD~1")
        self.assertTrue((tooling / "since.patch").is_file())
        out, plan, tooling = self.run_plan("--full")
        self.assertEqual((plan["selection"]["targets"], plan["selection"].get("since"), plan["selection"]["mode"]),
                         (["./..."], None, "full"))
        self.assertFalse((tooling / "since.patch").exists())
        out, plan, tooling = self.run_plan("calc/calc.go:15-23")  # Sign, outside the diff
        self.assertEqual((plan["selection"]["lines"], plan["selection"].get("since")), ({"calc/calc.go": [[15, 23]]},
                                                                                       None))

    def observe_prepare(self):
        """The kind's prepare step copies the file $PROGON_NARROWING names (tests.prepared_runner)."""
        self.profile.write_text(self.profile.read_text().replace(
            "[kind.mutation.options]", "prepare = [%s]\n[kind.mutation.options]" % OBSERVE_STEP, 1))

    def test_prepare_sees_the_caller_s_narrowing_never_the_diff_or_its_ranges(self):
        self.sample("gomutants")
        self.feature("gomutants")  # line 8 (Clamp) changes: the diff is not empty
        self.observe_prepare()
        for args, expected in (((), b""), (("--since", "HEAD~1"), b""),
                               (("calc/calc.go:15-23",), b"calc/calc.go:15-23\n")):
            with self.subTest(args=args):
                with runner_in(self.root / "layout"):
                    _, plan, _ = self.run_plan(*args)
                self.assertTrue(plan["selection"].get("since") or plan["selection"].get("lines"))  # narrowed all the same
                self.assertEqual(seen_in_prepare(self.started[-1], self.root / "layout"), expected)

    def test_a_mutation_run_writes_its_context(self):
        # row 7: the real preparation writes what the run's mutants are matched in
        from progon import store
        self.sample("gomutants")
        self.feature("gomutants")
        owner = str(self.repo / ".progon" / "demo.toml")
        expected = {"format": 1, "project": "demo", "kind": "mutation", "profile": owner,
                    "profile_used": str(self.profile.resolve()),
                    "workdir": ".", "tool": "gomutants", "group": None,
                    "sources": [{"index": 0, "dest": ".", "repo": "..", "exclude": []}],
                    "registry_profile": owner}
        for args, mode in (((), "diff"), (("--full",), "full"), (("./calc",), "targets")):
            with self.subTest(mode=mode):
                _, plan, _ = self.run_plan(*args)
                self.assertEqual(plan["context"], dict(expected, mode=mode))
                files = store.read_json(self.started[-1] / "snapshot-files.json")
                self.assertEqual(files["calc/calc.go"], [[0, "calc/calc.go"]])

    def test_each_part_of_a_split_has_its_context_and_its_group(self):
        from progon import store
        self.sample("gomutants")
        self.feature("gomutants")
        (self.repo / "shape").mkdir()
        (self.repo / "shape" / "shape.go").write_text("package shape\n\nfunc Area(w, h int) int {\n\treturn w * h\n}\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "a second package")
        self.observe_prepare()
        background = []
        with runner_in(self.root / "layout"), mock.patch("progon.orchestrate.start_background",
                                                         side_effect=lambda config, run_dir: background.append(run_dir)):
            code, _, err = self.run_("--background", "--split", "2", "./calc", "./shape")
        self.assertEqual((code, err, len(background)), (0, "", 2))
        # each part's prepare steps see the caller's narrowing, not the part's share ($PROGON_NARROWING)
        self.assertEqual([seen_in_prepare(run_dir, self.root / "layout") for run_dir in background],
                         [b"./calc\n./shape\n"] * 2)
        plans = [store.read_json(run_dir / "plan.json") for run_dir in background]
        self.assertEqual(len({plan["group"]["id"] for plan in plans}), 1)
        for run_dir, plan in zip(background, plans):
            self.assertEqual((plan["context"]["group"], plan["context"]["mode"], plan["context"]["tool"]),
                             (plan["group"]["id"], "targets", "gomutants"))
            self.assertTrue((Path(plan["context"]["profile"])).is_absolute())
            files = store.read_json(run_dir / "snapshot-files.json")  # each part its own, of the whole snapshot
            self.assertEqual((files["calc/calc.go"], files["shape/shape.go"]),
                             ([[0, "calc/calc.go"]], [[0, "shape/shape.go"]]))

    def profile_with_a_registry(self):
        """The sample with its profile in the tree (`conf/`), the registry committed next to it on `main`."""
        self.sample("gomutants")
        inside = self.repo / "conf" / "demo.toml"
        (inside.parent / "accepted").mkdir(parents=True)
        inside.write_text(self.profile.read_text().replace('root = "repo"', 'root = ".."'))
        (inside.parent / "accepted" / "demo.json").write_text('{"format": 1, "entries": []}\n')
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "profile and registry")
        self.profile = inside

    def edit_registry(self):
        (self.repo / "conf" / "accepted" / "demo.json").write_text('{"format": 1, "entries": [{"id": "r1"}]}\n')
        (self.repo / "conf" / "accepted" / ".lock").write_text("")
        (self.repo / "conf" / "accepted" / "demo.json.tmp").write_text("{")

    def test_a_registry_change_reaches_no_input_of_the_tool(self):
        # row 9a: a product change with a registry change against the product change alone
        from progon import script
        self.profile_with_a_registry()
        self.feature("gomutants")

        def inputs():
            _, plan, tooling = self.run_plan()
            src = tooling.parent
            tree = {path.relative_to(src).as_posix(): path.read_bytes() for path in src.rglob("*")
                    if path.is_file() and path != tooling / script.SCRIPT_NAME}  # the runner script names its run
            return plan["selection"], (tooling / script.SINCE_PATCH).read_bytes(), tree

        product_only = inputs()
        self.assertIn(b"calc/calc.go", product_only[1])
        self.assertNotIn("conf/accepted/demo.json", product_only[2])
        self.edit_registry()
        self.assertEqual(inputs(), product_only)

    def test_a_change_of_the_registry_alone_is_nothing_to_mutate(self):
        # edge 23: the same verdict as without the change, before any VM
        self.profile_with_a_registry()
        git(self.repo, "checkout", "-qb", "registry-only")
        unchanged = self.run_()
        self.edit_registry()
        changed = self.run_()
        self.assertEqual(changed, unchanged)
        code, out, _ = changed
        self.assertEqual(code, EXIT_TESTS_FAILED)
        self.assertIn(NOTHING, out.splitlines()[0])
        self.assertEqual(self.started, [])

    def test_a_run_of_another_kind_has_no_context(self):
        from progon import store
        self.sample("gomutants")
        code, _, err = self.main("demo", "unit")
        self.assertEqual((code, err), (0, ""))
        self.assertNotIn("context", store.read_json(self.started[-1] / "plan.json"))
        self.assertFalse((self.started[-1] / "snapshot-files.json").exists())

    def test_a_file_under_the_longer_dest_is_matched_by_the_source_that_put_it_there(self):
        # row 7a: the real preparation with nested destinations (`lib`, `lib/x`) writes the pairs [index, name] the
        # fingerprint takes its source from; another source under the same longer dest is another mutant. Each run's
        # report and the registry entry go through `show --survived`, which reads the manifest itself.
        from progon import acceptance, model, registry, store
        from tests.test_acceptance import place
        self.sample("gomutants")
        outer, inner = self.root / "outer", self.root / "inner"
        for repo, files in ((outer, {"a.py": "a\n"}), (inner, {"m.py": "m\n"})):
            repo.mkdir()
            for name, text in files.items():
                (repo / name).write_text(text)
            git(repo, "init", "-q")
            git(repo, "add", "-A")
            git(repo, "commit", "-qm", "init")
        self.profile.write_text(self.profile.read_text().replace(
            'root = "repo"\n', 'root = "."\n[[source]]\nrepo = "repo"\ndest = "."\n[[source]]\nrepo = "outer"\n'
            'dest = "lib"\n[[source]]\nrepo = "inner"\ndest = "lib/x"\n'))
        survivor = {"id": "1", "status": "Survived", "file": "lib/x/m.py", "location": {"start": {"line": 1}},
                    "mutatorName": "Boundary", "fingerprint": place(tree="lib/x/m.py")}  # as the adapter gives it

        def finished_run():
            """A real preparation, then the run's report with the survivor and its state finished, as it ends."""
            _, plan, _ = self.run_plan("--full")
            run_dir = self.started[-1]
            report = model.new_report({"run_id": run_dir.name})
            report["mutation"] = model.new_mutation(plan["context"]["tool"], [survivor], model.COMPLETE, "final")
            model.write_report(run_dir / "report.json", report)
            store.write_json(run_dir / "state.json", {"status": "finished", "started": 1, "finished": 2})
            return run_dir, plan, store.read_json(run_dir / "snapshot-files.json")

        def counters(run_dir):
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = main(["show", run_dir.name, "--survived"])
            self.assertEqual((code, err.getvalue()), (0, ""))
            [line] = [line for line in out.getvalue().splitlines() if line.startswith("survived ")]
            return line

        first, plan, origins = finished_run()
        self.assertEqual(origins["lib/x/m.py"], [[2, "m.py"]])
        # the profile is in no working tree: the run is one of the repository's profile (progon-344, registry.owned)
        form = acceptance.canonical(survivor, registry.owned(plan["context"]), acceptance.origins_of(first))
        self.assertIsNotNone(form)
        digest = acceptance.digest_of(form)
        entry = {"id": acceptance.entry_id(digest), "digest": digest, "fingerprint": form,
                 "readable": {"file": "lib/x/m.py", "line": 1, "source": form["place"]["fragment"],
                              "replacement": form["place"]["replacement"], "mutator": "Boundary"},
                 "reason": "equivalent", "run": first.name, "date": "2020-01-01T00:00:00Z"}
        target = Path(registry.path(registry.owner(plan["context"])[0], "demo"))
        self.assertEqual(target, self.repo / ".progon" / "accepted" / "demo.json")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(registry.dump([entry]))
        self.assertEqual(counters(first), "survived 1: to review 0 · accepted 1 · ambiguous 0 · nothing to review")
        (inner / "m.py").unlink()  # the same file under lib/x, now from the outer repository
        (outer / "x").mkdir()
        (outer / "x" / "m.py").write_text("m\n")
        other, _, origins = finished_run()
        self.assertEqual(origins["lib/x/m.py"], [[1, "x/m.py"]])
        self.assertEqual(counters(other), "survived 1: to review 1 · accepted 0 · ambiguous 0")
        (outer / "x" / "m.py").unlink()  # the control: the inner repository puts it there again
        (inner / "m.py").write_text("m\n")
        again, _, origins = finished_run()
        self.assertEqual(origins["lib/x/m.py"], [[2, "m.py"]])
        self.assertEqual(counters(again), "survived 1: to review 0 · accepted 1 · ambiguous 0 · nothing to review")

    def test_targets_of_other_tools_are_taken_exactly(self):
        for adapter, target, expected in (("stryker-js", "src/numbers.js", ["src/numbers.js"]),
                                          ("mutmut", "calc.core.x_sign*", ["calc.core.x_sign*"])):
            with self.subTest(adapter=adapter):
                shutil.rmtree(self.repo, ignore_errors=True)
                self.sample(adapter)
                self.feature(adapter)
                _, plan, _ = self.run_plan(target)
                self.assertEqual((plan["selection"]["targets"], plan["selection"].get("since")), (expected, None))


class RenameWithSincePathsTest(ModeCase):
    """A moved file keeps its old path under since_paths, so only its edited lines are the change."""

    def setUp(self):
        super().setUp()
        self.sample("stryker-js", 'since_paths = ["src/"]')
        git(self.repo, "checkout", "-qb", "feature")
        git(self.repo, "mv", "src/numbers.js", "src/moved.js")

    def assert_lines(self, expected):
        _, _, selection, since = self.resolve()
        self.assertEqual(since["changes"], {"src/moved.js": expected})
        self.assertEqual(since["renames"], {"src/moved.js": "src/numbers.js"})
        self.assertIn(b"src/numbers.js", since["patch"])  # both sides of the move reach the run's patch
        self.assertEqual(selection["targets"], ["src/moved.js:%d-%d" % tuple(r) for r in expected])

    def test_an_insertion_committed_or_staged_is_only_the_inserted_line(self):
        path = self.repo / "src" / "moved.js"
        path.write_text(path.read_text() + "// one more line\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "move and add")
        with self.subTest(stage="commit"):
            self.assert_lines([[20, 20]])
        git(self.repo, "reset", "-q", "--soft", "HEAD~1")  # the same move and line, staged
        with self.subTest(stage="staged"):
            self.assert_lines([[20, 20]])

    def test_a_replaced_line_and_a_removed_line(self):
        path = self.repo / "src" / "moved.js"
        edit(path, "v > hi", "hi < v")  # line 5
        git(self.repo, "add", "-A")
        self.assert_lines([[5, 5]])
        text = path.read_text().replace("  return 0;\n", "", 1)  # sign's last return: only removed
        path.write_text(text)
        git(self.repo, "add", "-A")
        _, _, _, since = self.resolve()
        self.assertEqual(since["renames"], {"src/moved.js": "src/numbers.js"})
        self.assertEqual(since["changes"], {"src/moved.js": [[5, 5]]})


class PlainMoveTest(ModeCase):
    """A file moved with plain `mv` and not staged is a rename as well: only its edited lines; the repository's index
    is not written. The patch the run gets turns the base into the working tree on those files."""

    def test_an_unstaged_move_with_an_insertion(self):
        self.sample("stryker-js", 'since_paths = ["src/"]')
        git(self.repo, "checkout", "-qb", "feature")
        package = (self.repo / "package.json").read_bytes()  # a file of the base, changed outside since_paths
        (self.repo / "package.json").write_bytes(package + b"\n")
        os.rename(self.repo / "src" / "numbers.js", self.repo / "src" / "moved.js")
        path = self.repo / "src" / "moved.js"
        path.write_text(path.read_text() + "// one more line\n")
        index = (self.repo / ".git" / "index").read_bytes()
        _, _, selection, since = self.resolve()
        self.assertEqual((self.repo / ".git" / "index").read_bytes(), index)
        self.assertEqual((since["changes"], since["renames"]), ({"src/moved.js": [[20, 20]]},
                                                                 {"src/moved.js": "src/numbers.js"}))
        self.assertEqual(selection["targets"], ["src/moved.js:20-20"])
        # The patch applied to the base: the new file with its line, the old one gone, nothing else touched.
        base = self.root / "base"
        subprocess.run(["git", "clone", "-q", str(self.repo), str(base)], check=True, capture_output=True)
        git(base, "checkout", "-q", since["base"])
        (self.root / "since.patch").write_bytes(since["patch"])
        git(base, "apply", str(self.root / "since.patch"))
        self.assertEqual((base / "src" / "moved.js").read_text(), path.read_text())
        self.assertFalse((base / "src" / "numbers.js").exists())
        self.assertEqual((base / "package.json").read_bytes(), package)  # the base's bytes, untouched

    def compute(self):
        from progon import since as since_module
        return since_module.compute(self.resolve("--full")[0], "main")

    def test_a_new_file_git_takes_for_binary_is_a_whole_new_file(self):
        self.sample("stryker-js", 'since_paths = ["src/"]')
        git(self.repo, "checkout", "-qb", "feature")
        os.rename(self.repo / "src" / "numbers.js", self.repo / "src" / "moved.js")  # a move beside it
        (self.repo / "src" / "wide.js").write_bytes("export const a = 1;\nexport const b = 2;".encode("utf-16"))
        (self.repo / ".gitattributes").write_text("src/plain.js -diff\n")
        (self.repo / "src" / "plain.js").write_text("export const c = 3;\nexport const d = 4;\n")
        since = self.compute()
        self.assertEqual(since["changes"]["src/wide.js"], [[1, 2]])  # the whole file, not left out
        self.assertEqual(since["changes"]["src/plain.js"], [[1, 2]])
        self.assertEqual(since["renames"], {"src/moved.js": "src/numbers.js"})
        self.assertNotIn("src/moved.js", since["changes"])  # moved as it was: no line of it changed

    def test_a_plain_move_that_only_removes_a_line_keeps_its_place(self):
        self.sample("stryker-js", 'since_paths = ["src/"]')
        git(self.repo, "checkout", "-qb", "feature")
        os.rename(self.repo / "src" / "numbers.js", self.repo / "src" / "moved.js")  # not staged
        path = self.repo / "src" / "moved.js"
        path.write_text(path.read_text().replace("  return 0;\n", "", 1))  # line 18 of sign, only removed
        since = self.compute()
        self.assertEqual(since["changes"], {})  # no line to mutate, not the whole file
        self.assertEqual(since["renames"], {"src/moved.js": "src/numbers.js"})
        self.assertEqual(since["deletions"], {"src/moved.js": [17]})
        self.assertEqual(since["removed"], {"src/moved.js": [["src/numbers.js", 18, 18]]})

    def test_a_new_wide_file_counts_its_lines_by_its_text(self):
        self.sample("stryker-js")
        git(self.repo, "checkout", "-qb", "feature")
        for name, text, encoding in (("lf.js", "a;\nb;\n", "utf-16"), ("crlf.js", "a;\r\nb;\r\n", "utf-16-be"),
                                     ("none.js", "a;\nb;", "utf-16"), ("wide32.js", "a;\nb;\n", "utf-32")):
            data = text.encode(encoding)
            if encoding == "utf-16-be":
                data = b"\xfe\xff" + data
            (self.repo / "src" / name).write_bytes(data)
        since = self.compute()
        for name in ("lf.js", "crlf.js", "none.js", "wide32.js"):
            self.assertEqual(since["changes"]["src/" + name], [[1, 2]], name)

    def test_a_failing_temporary_index_is_removed_and_the_repositorys_is_untouched(self):
        import glob
        import tempfile
        from progon import since as since_module
        from progon.errors import ProgonError
        self.sample("stryker-js")
        git(self.repo, "checkout", "-qb", "feature")
        os.rename(self.repo / "src" / "numbers.js", self.repo / "src" / "moved.js")
        index = (self.repo / ".git" / "index").read_bytes()
        pattern = os.path.join(tempfile.gettempdir(), "progon-index-*")
        before = set(glob.glob(pattern))
        real = since_module._git

        def failing(repo, *args, **kwargs):
            if args[0] == "add":
                raise ProgonError("snapshot", "git add failed")
            return real(repo, *args, **kwargs)
        with mock.patch.object(since_module, "_git", failing), self.assertRaises(ProgonError):
            self.compute()
        self.assertEqual(set(glob.glob(pattern)), before)
        self.assertEqual((self.repo / ".git" / "index").read_bytes(), index)
        self.compute()  # and after a run that worked
        self.assertEqual(set(glob.glob(pattern)), before)

    def test_a_staged_move_that_only_removes_a_line_keeps_its_place_and_base_path(self):
        self.sample("stryker-js", 'since_paths = ["src/"]')
        git(self.repo, "checkout", "-qb", "feature")
        git(self.repo, "mv", "src/numbers.js", "src/moved.js")
        path = self.repo / "src" / "moved.js"
        path.write_text(path.read_text().replace("  return 0;\n", "", 1))  # line 18 of sign, only removed
        git(self.repo, "add", "-A")
        from progon import since as since_module
        profile = self.resolve("--full")[0]
        since = since_module.compute(profile, "main", only={"src/moved.js", "src/numbers.js"})
        self.assertEqual(since["changes"], {})  # only removed: no line to mutate
        self.assertEqual(since["renames"], {"src/moved.js": "src/numbers.js"})
        self.assertEqual(since["deletions"], {"src/moved.js": [17]})
        self.assertEqual(since["removed"], {"src/moved.js": [["src/numbers.js", 18, 18]]})


class StrykerJsIncrementalOptionsTest(ModeCase):
    def test_the_profile_cannot_name_an_incremental_file_of_its_own(self):
        for line in ('args = ["--incremental"]', 'args = ["--incrementalFile", "saved.json"]',
                     'args = ["--incrementalFile=saved.json"]', 'command = ["npx", "stryker", "run", "--incremental"]'):
            with self.subTest(line=line):
                shutil.rmtree(self.repo, ignore_errors=True)
                self.sample("stryker-js", line)
                code, out, err = self.check("--full")
                self.assertEqual(code, EXIT_USAGE, out + err)
                self.assertIn("incremental", out + err)


class GomutantsPinnedVersionTest(ModeCase):
    """(progon-356) A profile pinned to any gomutants version gets no note before the run about its cache: the run keeps
    it on whatever the version, and progon reads it by its format (GomutantsChannelTest)."""

    def test_a_pinned_version_gets_no_note_about_its_cache(self):
        for options in ("", 'version = "v0.7.0"', 'version = "0.7.5"', 'version = "v0.8.0"', 'version = "v9.0.0"'):
            with self.subTest(options=options):
                if self.repo.exists():  # the sample of the subtest before
                    shutil.rmtree(self.repo)
                self.sample("gomutants", options)
                self.feature("gomutants")
                code, out, err = self.check()
                self.assertEqual(code, 0, err)
                self.assertNotIn("cache progon", out)


class GoPackagePatternsTest(ModeCase):
    def setUp(self):
        super().setUp()
        self.sample("gomutants")
        for package in ("shape", "calculator"):
            (self.repo / package).mkdir()
            (self.repo / package / (package + ".go")).write_text("package %s\n\nfunc One() int {\n\treturn 1\n}\n"
                                                                % package)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "packages")
        git(self.repo, "checkout", "-qb", "feature")
        edit(self.repo / "calc" / "calc.go", "v > hi", "hi < v")
        edit(self.repo / "shape" / "shape.go", "return 1", "return 1 + 0")

    def targets(self, default, options=""):
        self.profile.write_text(self.profile.read_text().replace("[kind.mutation.options]\n",
                                                                 "[kind.mutation.options]\n%s\n" % options)
                                + "[kind.mutation.selection]\ndefault = [%s]\n"
                                % ", ".join('"%s"' % d for d in default))
        return self.resolve()[2]["targets"]

    def test_the_profiles_patterns_and_since_paths_take_one_intersection(self):
        cases = ((["./calc"], 'since_paths = ["calc/", "shape/"]', ["./calc"]),
                 (["./calc/..."], 'since_paths = ["calc/", "shape/"]', ["./calc"]),
                 (["./..."], 'since_paths = ["calc/", "shape/"]', ["./calc", "./shape"]),
                 (["./calc", "example.com/other/..."], 'since_paths = ["calc/"]', ["./calc", "example.com/other/..."]),
                 (["./calc"], "", ["./calc"]))
        for default, options, expected in cases:
            with self.subTest(default=default, options=options):
                profile_text = self.profile.read_text()
                try:
                    self.assertEqual(self.targets(default, options), expected)
                finally:
                    self.profile.write_text(profile_text)

    def test_a_pattern_of_a_package_does_not_take_its_namesake(self):
        git(self.repo, "checkout", "-q", "--", ".")
        edit(self.repo / "calculator" / "calculator.go", "return 1", "return 1 + 0")
        from progon.errors import NothingToMutate
        with self.assertRaises(NothingToMutate):
            self.targets(["./calc/..."])

    def test_split_divides_the_intersection(self):
        (self.repo / "calc" / "deep").mkdir()
        (self.repo / "calc" / "deep" / "deep.go").write_text("package deep\n\nfunc Two() int {\n\treturn 2\n}\n")
        edit(self.repo / "calculator" / "calculator.go", "return 1", "return 1 + 0")  # changed, out of the selection
        self.targets(["./calc/..."], 'since_paths = ["calc/", "shape/", "calculator/"]')
        options, narrowing = cli._parse_run_args(["--split", "2", "--profile", str(self.profile)])
        profile, adapter, selection, since = self.resolve("--split", "2")
        plan = cli._plan(load_config(), profile, adapter, selection, options, narrowing, since)
        self.assertEqual(sorted(tuple(p["targets"]) for p in plan.selections), [("./calc",), ("./calc/deep",)])

    def test_the_root_pattern_takes_a_change_of_the_root_package(self):
        (self.repo / "root.go").write_text("package mgo\n\nfunc Root() int {\n\treturn 1\n}\n")
        self.assertEqual(self.targets(["."], 'since_paths = ["root.go", "calc/"]'), ["."])

    def test_an_import_path_alone_is_left_to_go_and_cannot_be_split(self):
        self.assertEqual(self.targets(["example.com/mgo/calc"]), ["example.com/mgo/calc"])
        code, _, err = self.check("--split", "2")
        self.assertEqual(code, EXIT_USAGE)

    def test_split_on_a_test_kind_is_refused_before_anything(self):
        for command in (self.check, self.main):
            with self.subTest(command=command.__name__):
                args = ("check", "demo", "unit", "--split", "2") if command == self.check else (
                    "demo", "unit", "--split", "2")
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    code = main(list(args) + ["--profile", str(self.profile)])
                self.assertEqual(code, EXIT_USAGE)
                self.assertIn("--split", err.getvalue())


class MutmutSincePathsTest(ModeCase):
    def test_a_replaced_line_outside_since_paths_selects_nothing(self):
        self.sample("mutmut", 'since_paths = ["calc/core.py"]')
        (self.repo / "calc" / "other.py").write_text("def double(v):\n    return v * 2\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "other")
        git(self.repo, "checkout", "-qb", "feature")
        edit(self.repo / "calc" / "core.py", "v > hi", "hi < v")
        edit(self.repo / "calc" / "other.py", "v * 2", "2 * v")  # a replaced line: in `removed` as well
        _, _, selection, since = self.resolve()
        self.assertEqual(selection["targets"], ["calc.core.x_clamp__mutmut_*"])
        self.assertEqual(sorted(since["removed"]), ["calc/core.py"])


class StrykerNetDiffTest(ModeCase):
    """A Stryker.NET diff run without targets mutates the changed lines only."""

    def test_an_unchanged_function_of_the_changed_file_and_a_changed_test_project_add_nothing(self):
        self.sample("stryker-net")
        self.feature("stryker-net")  # Clamp's line 11 changes, Sign stays
        csproj = self.repo / "Calc.Tests" / "Calc.Tests.csproj"
        csproj.write_text(csproj.read_text().replace("<IsPackable>false</IsPackable>",
                                                     "<IsPackable>false</IsPackable><Nullable>enable</Nullable>"))
        tests = self.repo / "Calc.Tests" / "NumbersTests.cs"
        tests.write_text(tests.read_text() + "\n// a change of the tests\n")
        _, adapter, selection, since = self.resolve()
        self.assertEqual(sorted(since["changes"]), ["Calc.Tests/Calc.Tests.csproj", "Calc.Tests/NumbersTests.cs",
                                                    "Calc/Numbers.cs"])
        self.assertEqual(selection["targets"], ["Calc/Numbers.cs{167..187}"])
        from progon import script
        from progon.script import test_context
        ctx = test_context(load_config_profile(self, "mutation"), "stryker-net", script.Paths())
        fragment = adapter.test_fragment(load_config_profile(self, "mutation"), selection, ctx)
        argv = fragment_argv(fragment)
        self.assertNotIn("--since:progon-since-base", argv)
        self.assertEqual(argv[argv.index("--mutate") + 1], "/work/repo/Calc/Numbers.cs{167..187}")

    def test_split_parts_are_the_changed_product_files_never_a_test_file(self):
        self.sample("stryker-net")
        git(self.repo, "checkout", "-qb", "feature")
        edit(self.repo / "Calc" / "Numbers.cs", "v > hi", "hi < v")
        edit(self.repo / "Calc" / "Numbers.cs", "if (v > 0)", "if (0 < v)")
        (self.repo / "Calc" / "Extra.cs").write_text("namespace Calc;\n\npublic static class Extra\n{\n"
                                                     "    public static int Twice(int v) => v * 2;\n}\n")
        tests = self.repo / "Calc.Tests" / "NumbersTests.cs"
        tests.write_text(tests.read_text() + "\n// a change of the tests\n")
        code, out, _ = self.check("--split", "2")
        self.assertEqual(code, 0)
        parts = sorted(re.findall(r"^  part \d: --since main: (\d+) range\(s\) in 1 file\(s\)$", out, re.M))
        self.assertEqual(parts, ["1", "2"])  # Extra.cs (one new range), Numbers.cs (two); no part for the tests
        code, _, err = self.check("--split", "3")
        self.assertEqual(code, EXIT_USAGE)  # two units of the product, not three
        options, narrowing = cli._parse_run_args(["--split", "2", "--profile", str(self.profile)])
        profile, adapter, selection, since = self.resolve("--split", "2")
        plan = cli._plan(load_config(), profile, adapter, selection, options, narrowing, since)
        parts = sorted(part["targets"][0].split("{")[0] for part in plan.selections)
        self.assertEqual(parts, ["Calc/Extra.cs", "Calc/Numbers.cs"])  # what each part hands to --mutate

    def test_targets_that_miss_every_changed_line_are_nothing_to_mutate(self):
        self.sample("stryker-net")
        (self.repo / "Calc" / "Extra.cs").write_text("namespace Calc;\n\npublic static class Extra\n{\n"
                                                     "    public static int Twice(int v) => v * 2;\n}\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "extra")
        git(self.repo, "checkout", "-qb", "feature")
        edit(self.repo / "Calc" / "Extra.cs", "v * 2", "2 * v")
        self.profile.write_text(self.profile.read_text() + '[kind.mutation.selection]\ndefault = ["Calc/Numbers.cs"]\n')
        for args in ([], ["--since", "main"]):
            with self.subTest(args=args):
                code, out, err = self.run_(*args)
                self.assertEqual((code, err), (EXIT_TESTS_FAILED, ""))
                self.assertIn(NOTHING, out)

    def test_named_targets_with_since_take_the_changed_lines_within_them_never_strykers_since(self):
        # Stryker.NET's own --since reads a git diff of the tree it builds in, where build output (bin/, obj/, a
        # BaseIntermediateOutputPath elsewhere, TestResults) is a change: progon gives named targets the changed
        # lines, as a diff run without targets, and never --since:
        self.sample("stryker-net")
        (self.repo / "Calc" / "Extra.cs").write_text("namespace Calc;\n\npublic static class Extra\n{\n"
                                                     "    public static int Twice(int v) => v * 2;\n}\n")
        for name in ("Calc.Tests/bin/Debug/Calc.Tests.dll", "Calc/obj/project.assets.json",
                     "artifacts/obj/Calc/project.assets.json"):  # build output the project committed
            (self.repo / name).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / name).write_text("built\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "extra and build output")
        self.feature("stryker-net")  # Numbers.cs line 11 changes; Extra.cs stays
        for name in ("Calc.Tests/bin/Debug/Calc.Tests.dll", "artifacts/obj/Calc/project.assets.json",
                     "Calc.Tests/TestResults/run.trx", "out/Calc.dll"):  # build output changed or added since
            (self.repo / name).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / name).write_text("built again\n")
        from progon import script
        from progon.script import test_context
        for targets, kept in ((["Calc/Numbers.cs", "Calc/Extra.cs"], ["Calc/Numbers.cs{167..187}"]),
                              (["Calc/*.cs"], ["Calc/Numbers.cs{167..187}"]),
                              (["Calc/Numbers.cs:9-12"], ["Calc/Numbers.cs{167..187}"])):  # within the target's lines
            with self.subTest(targets=targets):
                profile, adapter, selection, _ = self.resolve("--since", "main", *targets)
                self.assertEqual(selection["targets"], kept)
                self.assertNotIn("needs_patch", selection["since"])
                ctx = test_context(load_config_profile(self, "mutation"), "stryker-net", script.Paths())
                argv = fragment_argv(adapter.test_fragment(profile, selection, ctx))
                self.assertFalse([a for a in argv if a.startswith("--since")])
                self.assertEqual([argv[i + 1] for i, a in enumerate(argv) if a == "--mutate"],
                                 ["/work/repo/" + t for t in kept])

    def test_named_target_globs_and_ranges_with_since_measure_what_they_name(self):
        from progon import script
        from progon.script import test_context
        self.sample("stryker-net")
        (self.repo / "Calc" / "Words.cs").write_text("namespace Calc;\n\npublic static class Words\n{\n"
                                                     "    public static int Len(string s) => s.Length;\n}\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "words")
        git(self.repo, "checkout", "-qb", "feature")
        # both files change; in Numbers.cs one condition over two lines (11 and 12)
        edit(self.repo / "Calc" / "Numbers.cs", "        if (v > hi)\n        {", "        if (v > hi\n            && lo <= hi)\n        {")
        edit(self.repo / "Calc" / "Words.cs", "s.Length", "s.Length + 0")
        git(self.repo, "commit", "-qam", "feature change")

        def mutate(*targets):
            profile, adapter, selection, _ = self.resolve("--since", "main", *targets)
            ctx = test_context(load_config_profile(self, "mutation"), "stryker-net", script.Paths())
            argv = fragment_argv(adapter.test_fragment(profile, selection, ctx))
            return [argv[i + 1] for i, a in enumerate(argv) if a == "--mutate"]
        # DotNet.Glob's [!W] is a negated class: Numbers.cs, never Words.cs
        self.assertEqual([m.split("{")[0] for m in mutate("Calc/[!W]*.cs")], ["/work/repo/Calc/Numbers.cs"])
        self.assertEqual([m.split("{")[0] for m in mutate("Calc/[W]*.cs")], ["/work/repo/Calc/Words.cs"])
        # two ranged targets that touch: each its own --mutate, so the condition across both lines is in neither
        two = mutate("Calc/Numbers.cs:11-11", "Calc/Numbers.cs:12-12")
        self.assertEqual(len(two), 2)
        self.assertTrue(all(m.count("{") == 1 for m in two))

    def test_the_projects_own_since_and_baseline_are_turned_off_in_a_diff_and_a_full_run(self):
        import json
        self.sample("stryker-net")
        config = {"stryker-config": {"since": {"target": "main"}, "baseline": {"provider": "Dashboard"},
                                     "mutation-level": "Complete"}}
        (self.repo / "Calc.Tests" / "stryker-config.json").write_text(json.dumps(config))
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "config")
        self.feature("stryker-net")
        from progon import orchestrate
        for args in ([], ["--full"], ["--full", "--baseline"]):
            with self.subTest(args=args):
                profile, adapter, selection, _ = self.resolve(*args)
                options, _ = cli._parse_run_args(list(args))
                run_dir = orchestrate.prepare(load_config(), profile, adapter, selection, options)
                sent = json.loads((run_dir / "src" / ".progon-run" / "stryker-no-since.json").read_text())
                section = sent["stryker-config"]
                self.assertEqual((section["since"]["enabled"], "baseline" in section, section["mutation-level"]),
                                 (False, False, "Complete"))
        # Named targets: the config's own since stays, its baseline goes all the same (no state without the opt-in).
        run_dir = orchestrate.prepare(load_config(), *self.resolve("Calc/Numbers.cs")[:3], {})
        section = json.loads((run_dir / "src" / ".progon-run" / "stryker-no-since.json").read_text())["stryker-config"]
        self.assertEqual((section["since"], "baseline" in section), ({"target": "main"}, False))

    def wrapped(self, config, args=None, command='["sh", "-ec", "cd Calc.Tests && exec dotnet stryker \\"$@\\"", "s"]'):
        """The sample run from the repository root by a command that changes into the test project, where `config`
        is its stryker-config.json (as Stryker.NET reads it from its working directory); `feature` changes Numbers.cs."""
        import json
        self.sample("stryker-net", "command = %s\n%s" % (command, "args = %s" % json.dumps(args) if args else ""))
        self.profile.write_text(self.profile.read_text().replace('workdir = "Calc.Tests"', ""))
        (self.repo / "Calc.Tests" / "stryker-config.json").write_text(json.dumps({"stryker-config": config}))
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "config")
        self.feature("stryker-net")

    def test_a_config_a_changing_directory_command_reads_and_progon_does_not_see_is_refused_before_the_run(self):
        # (progon-270) Stryker.NET reads stryker-config.json in the directory the command changes into, never seen in
        # workdir: its own since stayed on in a diff run, in a tree that is no git repository ("Could not locate git
        # repository"), and no mutant was measured.
        self.wrapped({"since": {"enabled": True, "target": "main"}})
        for args in ([], ["--since", "main"], ["--full"], ["--since", "main", "Calc/Numbers.cs"]):
            with self.subTest(args=args):
                code, out, err = self.check(*args)
                self.assertEqual(code, EXIT_USAGE, out)
                self.assertIn("Calc.Tests/stryker-config.json", err)
                self.assertIn('["--config-file", "Calc.Tests/stryker-config.json"]', err)
        # named targets without --since keep the config's since (config_since = "keep"): nothing for progon to change
        self.assertEqual(self.check("Calc/Numbers.cs")[0], 0)

    def test_a_config_whose_since_and_baseline_are_off_or_a_plain_dotnet_stryker_is_not_refused(self):
        with self.subTest("since and baseline enabled: false"):
            self.wrapped({"since": {"enabled": False}, "baseline": {"enabled": False}})
            self.assertEqual(self.check()[0], 0)
        shutil.rmtree(self.repo)
        with self.subTest("`dotnet stryker` runs in workdir, where there is no config: it reads none"):
            self.wrapped({"since": {"target": "main"}}, command='["dotnet", "stryker"]')
            self.assertEqual(self.check()[0], 0)

    def test_a_config_outside_workdir_is_refused_too_and_the_args_may_name_it_from_workdir(self):
        # a command that changes into a parent (or sibling) of workdir reads a config no scan of workdir sees
        import json
        self.sample("stryker-net", 'command = ["sh", "-ec", "cd .. && exec dotnet stryker \\"$@\\"", "s"]')
        (self.repo / "stryker-config.json").write_text(json.dumps({"stryker-config": {"since": {"target": "main"}}}))
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "config")
        self.feature("stryker-net")
        code, out, err = self.check()
        self.assertEqual(code, EXIT_USAGE, out)
        self.assertIn('["--config-file", "../stryker-config.json"]', err)
        self.profile.write_text(self.profile.read_text().replace(
            "command = ", 'args = ["--config-file", "../stryker-config.json"]\ncommand = '))
        self.assertEqual(self.check()[0], 0)

    def test_a_config_in_workdir_and_another_compete_and_the_args_choose(self):
        # the config in workdir is the one progon reads and plans with; a command that changes into a test project
        # with a config of its own may read that one (another unit filter, its baseline): progon does not choose
        import json
        from progon import orchestrate, script
        from progon.script import test_context
        self.wrapped({"test-case-filter": "Category=Fast"})
        (self.repo / "stryker-config.json").write_text(json.dumps({"stryker-config": {"test-case-filter": "Category=Slow"}}))
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "root config")
        for args in ([], ["Calc/Numbers.cs"]):
            with self.subTest(args=args):
                code, out, err = self.check(*args)
                self.assertEqual(code, EXIT_USAGE, out)
                self.assertIn("the config in workdir, stryker-config.json, competes with Calc.Tests/stryker-config.json",
                              err)
                self.assertIn('["--config-file", "Calc.Tests/stryker-config.json"]', err)
        # named in the args: that file, by absolute path, its filter as it is
        self.profile.write_text(self.profile.read_text().replace(
            "command = ", 'args = ["--config-file", "Calc.Tests/stryker-config.json"]\ncommand = '))
        profile, adapter, selection, _ = self.resolve("Calc/Numbers.cs")
        orchestrate.prepare(load_config(), profile, adapter, selection, {})
        ctx = test_context(load_config_profile(self, "mutation"), "stryker-net", script.Paths())
        argv = fragment_argv(adapter.test_fragment(profile, selection, ctx))
        self.assertEqual([argv[i + 1] for i, a in enumerate(argv) if a == "--config-file"],
                         ["/work/repo/Calc.Tests/stryker-config.json"])

    def test_a_lone_config_in_workdir_reaches_a_changing_directory_command_by_absolute_path(self):
        import json
        from progon import orchestrate, script
        from progon.script import test_context
        self.sample("stryker-net", 'command = ["sh", "-ec", "cd Calc && exec dotnet stryker \\"$@\\"", "s"]')
        (self.repo / "Calc.Tests" / "stryker-config.json").write_text(
            json.dumps({"stryker-config": {"mutation-level": "Standard"}}))
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "config")
        self.feature("stryker-net")
        profile, adapter, selection, _ = self.resolve("Calc/Numbers.cs")
        orchestrate.prepare(load_config(), profile, adapter, selection, {})
        ctx = test_context(load_config_profile(self, "mutation"), "stryker-net", script.Paths())
        argv = fragment_argv(adapter.test_fragment(profile, selection, ctx))
        self.assertEqual([argv[i + 1] for i, a in enumerate(argv) if a == "--config-file"],
                         ["/work/repo/Calc.Tests/stryker-config.json"])

    def test_a_linked_config_is_refused_and_named_in_the_args_as_a_file_is(self):
        # the snapshot keeps a symlink, and a command that changes into its directory reads the config it names:
        # the check refuses it as the run does, and the args line the refusal gives is one the check takes
        import json
        from progon import orchestrate
        self.sample("stryker-net", 'command = ["sh", "-ec", "cd Calc.Tests && exec dotnet stryker \\"$@\\"", "s"]')
        self.profile.write_text(self.profile.read_text().replace('workdir = "Calc.Tests"', ""))
        (self.repo / "shared.json").write_text(json.dumps({"stryker-config": {"since": {"target": "main"}}}))
        (self.repo / "Calc.Tests" / "stryker-config.json").symlink_to("../shared.json")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "linked config")
        self.feature("stryker-net")
        code, out, err = self.check()
        self.assertEqual(code, EXIT_USAGE, out)
        self.assertIn('["--config-file", "Calc.Tests/stryker-config.json"]', err)
        with self.assertRaisesRegex(UsageError, "Calc.Tests/stryker-config.json sets a since or baseline"):
            self.resolve()  # the run refuses it as the check does, before its snapshot
        self.profile.write_text(self.profile.read_text().replace(
            "command = ", 'args = ["--config-file", "Calc.Tests/stryker-config.json"]\ncommand = '))
        code, out, err = self.check()
        self.assertEqual(code, 0, err)
        profile, adapter, selection, _ = self.resolve()
        orchestrate.prepare(load_config(), profile, adapter, selection, {})

    def test_a_linked_config_whose_file_the_snapshot_leaves_out_is_none(self):
        # the run's tree has the link and not what it names: Stryker.NET finds no config there, and progon neither
        # refuses for it nor offers it as the args' config file
        import json
        from progon import orchestrate
        self.sample("stryker-net", 'command = ["sh", "-ec", "cd Calc.Tests && exec dotnet stryker \\"$@\\"", "s"]')
        self.profile.write_text(self.profile.read_text().replace('workdir = "Calc.Tests"', "")
                                + '\n[[source]]\nexclude = ["local.json"]\n')
        (self.repo / "local.json").write_text(json.dumps({"stryker-config": {"since": {"target": "main"}}}))
        (self.repo / "Calc.Tests" / "stryker-config.json").symlink_to("../local.json")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "linked local config")
        self.feature("stryker-net")
        code, out, err = self.check()
        self.assertEqual(code, 0, err)
        profile, adapter, selection, _ = self.resolve()
        orchestrate.prepare(load_config(), profile, adapter, selection, {})
        self.profile.write_text(self.profile.read_text().replace(
            "command = ", 'args = ["--config-file", "Calc.Tests/stryker-config.json"]\ncommand = '))
        code, out, err = self.check()
        self.assertEqual(code, EXIT_USAGE, out)
        self.assertIn("is not in the snapshot", err)

    def test_a_yaml_config_beside_the_workdir_json_one_is_not_read_and_does_not_compete(self):
        # Stryker.NET reads the first of stryker-config.json, .yml, .yaml of a directory
        import json
        self.sample("stryker-net", 'command = ["sh", "-ec", "exec dotnet stryker \\"$@\\"", "s"]')
        (self.repo / "Calc.Tests" / "stryker-config.json").write_text(
            json.dumps({"stryker-config": {"test-case-filter": "Category=Fast"}}))
        (self.repo / "Calc.Tests" / "stryker-config.yaml").write_text("stryker-config:\n  since: true\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "configs")
        self.feature("stryker-net")
        code, out, err = self.check()
        self.assertEqual(code, 0, err)

    def test_a_yaml_config_beside_the_json_one_a_changing_directory_command_reads_is_not_read(self):
        self.wrapped({"test-case-filter": "Category=Fast"})
        (self.repo / "Calc.Tests" / "stryker-config.yaml").write_text("stryker-config:\n  since: true\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "yaml beside")
        code, out, err = self.check()
        self.assertEqual(code, 0, err)

    def test_a_config_that_is_not_json_is_not_offered_as_the_args_config_file(self):
        self.sample("stryker-net", 'command = ["sh", "-ec", "cd b && exec dotnet stryker \\"$@\\"", "s"]')
        self.profile.write_text(self.profile.read_text().replace('workdir = "Calc.Tests"', ""))
        (self.repo / "a").mkdir()
        (self.repo / "a" / "stryker-config.json").write_text("{ not json")
        (self.repo / "b").mkdir()
        (self.repo / "b" / "stryker-config.json").write_text('{"stryker-config": {"since": {"target": "main"}}}')
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "configs")
        self.feature("stryker-net")
        code, out, err = self.check()
        self.assertEqual(code, EXIT_USAGE, out)
        self.assertIn("a/stryker-config.json, b/stryker-config.json", err)
        self.assertIn('["--config-file", "b/stryker-config.json"]', err)

    def test_a_config_progon_cannot_read_is_not_offered_as_the_args_config_file(self):
        self.sample("stryker-net", 'command = ["sh", "-ec", "cd Calc.Tests && exec dotnet stryker \\"$@\\"", "s"]')
        self.profile.write_text(self.profile.read_text().replace('workdir = "Calc.Tests"', ""))
        (self.repo / "Calc.Tests" / "stryker-config.yml").write_text("stryker-config:\n  since:\n    enabled: false\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "config")
        self.feature("stryker-net")
        code, out, err = self.check()
        self.assertEqual(code, EXIT_USAGE, out)
        self.assertIn("Calc.Tests/stryker-config.yml", err)
        self.assertIn("progon reads a config only as JSON", err)
        self.assertNotIn('["--config-file"', err)

    def test_the_args_config_file_is_relative_to_workdir_and_reaches_stryker_by_absolute_path(self):
        import json
        from progon import orchestrate, script
        from progon.script import test_context
        self.wrapped({"since": {"target": "main"}}, args=["--config-file", "Calc.Tests/stryker-config.json"])
        # a diff run: progon's copy, its since off
        profile, adapter, selection, _ = self.resolve()
        run_dir = orchestrate.prepare(load_config(), profile, adapter, selection, {})
        sent = json.loads((run_dir / "src" / ".progon-run" / "stryker-no-since.json").read_text())
        self.assertFalse(sent["stryker-config"]["since"]["enabled"])
        ctx = test_context(load_config_profile(self, "mutation"), "stryker-net", script.Paths())
        argv = fragment_argv(adapter.test_fragment(profile, selection, ctx))
        self.assertEqual([argv[i + 1] for i, a in enumerate(argv) if a == "--config-file"],
                         ["/work/repo/.progon-run/stryker-no-since.json"])
        # named targets keep the config as it is: the project's file, by absolute path, so the command's own
        # directory does not change which file Stryker.NET reads
        profile, adapter, selection, _ = self.resolve("Calc/Numbers.cs")
        orchestrate.prepare(load_config(), profile, adapter, selection, {})
        argv = fragment_argv(adapter.test_fragment(profile, selection, ctx))
        self.assertEqual([argv[i + 1] for i, a in enumerate(argv) if a == "--config-file"],
                         ["/work/repo/Calc.Tests/stryker-config.json"])


class StrykerNetScopeTest(ModeCase):
    """What a Stryker.NET diff run without named targets keeps: the changed lines, within the profile's targets and
    the project config's mutate, never a test project's files; the config as Stryker.NET reads it."""

    def setUp(self):
        super().setUp()
        self.sample("stryker-net")
        (self.repo / "Calc" / "Extra.cs").write_text("namespace Calc;\n\npublic static class Extra\n{\n"
                                                     "    public static int Twice(int v) => v * 2;\n}\n")
        (self.repo / "Calc" / "Model.Generated.cs").write_text("namespace Calc;\n\npublic static class Model\n{\n"
                                                               "    public static int One() => 1;\n}\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "more files")
        git(self.repo, "checkout", "-qb", "feature")

    def change(self, *names):
        edits = {"Numbers.cs": ("v > hi", "hi < v"), "Extra.cs": ("v * 2", "2 * v"),
                 "Model.Generated.cs": ("=> 1", "=> 2"),
                 "csproj": ("<IsPackable>false</IsPackable>",
                            "<IsPackable>false</IsPackable><Nullable>enable</Nullable>"),
                 "NumbersTests.cs": ("namespace Calc.Tests;", "namespace Calc.Tests; // changed")}
        for name in names:
            path = (self.repo / "Calc.Tests" / "Calc.Tests.csproj" if name == "csproj" else
                    self.repo / ("Calc.Tests" if name.endswith("Tests.cs") else "Calc") / name)
            edit(path, *edits[name])

    def default(self, *patterns):
        self.profile.write_text(self.profile.read_text() + "[kind.mutation.selection]\ndefault = [%s]\n"
                                % ", ".join('"%s"' % p for p in patterns))

    def config(self, document, name="stryker-config.json", directory="Calc.Tests"):
        import json
        (self.repo / directory / name).write_text(document if isinstance(document, str) else json.dumps(document))

    def test_the_profiles_targets_limit_the_changed_lines_and_the_split(self):
        self.change("Numbers.cs", "Extra.cs", "csproj")
        self.default("Calc/Numbers.cs")
        _, _, selection, _ = self.resolve()
        self.assertEqual(selection["targets"], ["Calc/Numbers.cs{167..187}"])  # line 11 only, not Extra.cs
        self.assertNotIn("needs_patch", selection["since"])
        from progon.adapters.stryker_net import posix_cksum
        self.assertEqual(selection["since"]["span_sums"],  # of the bytes the spans were counted on
                         {"Calc/Numbers.cs": "%d %d" % posix_cksum((self.repo / "Calc" / "Numbers.cs").read_bytes())})
        self.assertEqual(self.resolve("--since", "main")[2]["targets"], ["Calc/Numbers.cs{167..187}"])
        code, out, _ = self.check("--split", "2")
        self.assertEqual(code, EXIT_USAGE)  # one unit within the profile's targets, not two parts
        # A ranged target of the profile keeps only the part of the spans inside it.
        self.profile.write_text(self.profile.read_text().replace('default = ["Calc/Numbers.cs"]',
                                                                 'default = ["Calc/Numbers.cs:11-12"]'))
        self.assertEqual(self.resolve()[2]["targets"], ["Calc/Numbers.cs{167..187}"])
        self.profile.write_text(self.profile.read_text().replace('"Calc/Numbers.cs:11-12"', '"Calc/Numbers.cs:12-14"'))
        code, out, _ = self.run_()
        self.assertEqual(code, EXIT_TESTS_FAILED)  # no changed line inside 12-14
        self.assertIn(NOTHING, out)

    def test_a_named_target_with_since_gets_the_changed_lines_not_stryker_nets_since(self):
        self.change("Numbers.cs")
        _, _, selection, _ = self.resolve("--since", "main", "Calc/Numbers.cs")
        self.assertEqual((selection["targets"], "needs_patch" in selection["since"]),
                         (["Calc/Numbers.cs{167..187}"], False))

    def test_the_configs_mutate_exclusions_stay(self):
        import json
        self.config({"stryker-config": {"mutate": ["**/*.cs", "!**/*.Generated.cs"]}})
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "config")
        self.change("Numbers.cs", "Model.Generated.cs")
        profile, adapter, selection, _ = self.resolve()
        self.assertEqual(selection["targets"], ["Calc/Numbers.cs{167..187}"])
        from progon import script
        argv = fragment_argv(adapter.test_fragment(profile, selection, script.test_context(profile, "stryker-net",
                                                                                           script.Paths())))
        mutate = [argv[i + 1] for i, word in enumerate(argv) if word == "--mutate"]
        self.assertEqual(mutate, ["/work/repo/Calc/Numbers.cs{167..187}", "!**/*.Generated.cs"])

    def test_test_projects_come_from_the_config_wherever_workdir_is(self):
        self.change("Numbers.cs", "NumbersTests.cs")
        # Stryker.NET started in the product's directory with the test project named in its config.
        self.profile.write_text(self.profile.read_text().replace('workdir = "Calc.Tests"', 'workdir = "Calc"'))
        self.config({"stryker-config": {"test-projects": ["../Calc.Tests/Calc.Tests.csproj"]}}, directory="Calc")
        _, _, selection, _ = self.resolve()
        self.assertEqual(selection["targets"], ["Calc/Numbers.cs{167..187}"])
        # From the repository root, the same test project named on the command line.
        self.profile.write_text(self.profile.read_text().replace('workdir = "Calc"', 'workdir = "."').replace(
            "[kind.mutation.options]\n",
            '[kind.mutation.options]\nargs = ["--test-project", "Calc.Tests/Calc.Tests.csproj"]\n'))
        _, _, selection, _ = self.resolve()
        self.assertEqual(selection["targets"], ["Calc/Numbers.cs{167..187}"])

    def test_a_config_with_comments_is_read_and_yaml_is_refused(self):
        from progon import orchestrate
        self.change("Numbers.cs")
        self.config('{ // the config of the team\n "stryker-config": { "since": { "target": "main" } } /* end */ }')
        for args in ([], ["--full"]):
            with self.subTest(args=args):
                run_dir = orchestrate.prepare(load_config(), *self.resolve(*args)[:3], {})
                import json
                sent = json.loads((run_dir / "src" / ".progon-run" / "stryker-no-since.json").read_text())
                self.assertIs(sent["stryker-config"]["since"]["enabled"], False)
        (self.repo / "Calc.Tests" / "stryker-config.json").unlink()
        self.config("stryker-config:\n  since:\n    target: main\n", name="stryker-config.yml")
        self.assertEqual(self.run_()[0], EXIT_USAGE)  # the diff reads the config's mutate
        with mock.patch("progon.orchestrate.supervise", return_value=0), \
                mock.patch("progon.cli.auto_update", return_value=None), \
                mock.patch("progon.server.local_transport", return_value=object()):
            self.assertEqual(self.run_("--full")[0], EXIT_USAGE)  # the full run cannot turn its since off
            self.assertEqual(self.run_("Calc/Numbers.cs")[0], EXIT_USAGE)  # its baseline could not be left out

    def test_a_config_file_of_the_args_is_the_one_progon_changes(self):
        import json
        from progon import orchestrate, script
        self.change("Numbers.cs")
        self.config({"stryker-config": {"since": {"target": "main"}}}, name="custom.json")
        self.profile.write_text(self.profile.read_text().replace(
            "[kind.mutation.options]\n", '[kind.mutation.options]\nargs = ["--config-file", "custom.json"]\n'))
        profile, adapter, selection, _ = self.resolve("--full")
        run_dir = orchestrate.prepare(load_config(), profile, adapter, selection, {})
        sent = json.loads((run_dir / "src" / ".progon-run" / "stryker-no-since.json").read_text())
        self.assertIs(sent["stryker-config"]["since"]["enabled"], False)
        argv = fragment_argv(adapter.test_fragment(profile, selection, script.test_context(profile, "stryker-net",
                                                                                           script.Paths())))
        files = [argv[i + 1] for i, word in enumerate(argv) if word == "--config-file"]
        self.assertEqual(files, ["/work/repo/.progon-run/stryker-no-since.json"])

    def test_changed_lines_that_cannot_be_spans_are_a_usage_error_not_the_whole_file(self):
        (self.repo / "Calc" / "Numbers.cs").write_bytes((self.repo / "Calc" / "Numbers.cs").read_bytes()
                                                        + b"// \xff\xfe not text\n")
        code, out, _ = self.check()
        self.assertEqual(code, EXIT_USAGE)
        self.assertNotIn(NOTHING, out)

    # Who decides what a Stryker.NET run mutates: progon's diff and named targets, the profile's patterns and
    # exclusions, the project config as Stryker.NET reads it; what cannot be told apart is refused.

    def plan(self, *args):
        options, narrowing = cli._parse_run_args(list(args) + ["--profile", str(self.profile)])
        profile, adapter, selection, since = self.resolve(*args)
        return cli._plan(load_config(), profile, adapter, selection, options, narrowing, since)

    def test_an_exclusion_of_the_profile_goes_to_every_part_and_cuts_the_spans(self):
        self.change("Numbers.cs", "Extra.cs", "Model.Generated.cs")
        self.default("Calc/**/*.cs", "!Calc/Model.Generated.cs")
        plan = self.plan()  # the estimate takes the units too
        self.assertEqual(plan.selections[0]["targets"], ["Calc/Extra.cs{45..90}", "Calc/Numbers.cs{167..187}",
                                                         "!Calc/Model.Generated.cs"])
        parts = self.plan("--split", "2").selections
        self.assertEqual(sorted(tuple(p["targets"]) for p in parts),
                         [("Calc/Extra.cs{45..90}", "!Calc/Model.Generated.cs"),
                          ("Calc/Numbers.cs{167..187}", "!Calc/Model.Generated.cs")])
        # A ranged exclusion is Stryker.NET's: passed on as it is, never subtracted (a mutant that only overlaps it
        # stays); a span it holds whole is dropped beforehand. Line 11 is 167..187.
        for exclusion, numbers in (("{170..180}", "Calc/Numbers.cs{167..187}"), ("{160..180}", "Calc/Numbers.cs{167..187}"),
                                   ("{167..187}", None), ("{160..200}", None), ("{0..10}{160..200}", None)):
            with self.subTest(exclusion=exclusion):
                self.profile.write_text(re.sub(r'"!Calc/[^"]*"', '"!Calc/Numbers.cs%s"' % exclusion,
                                               self.profile.read_text()))
                expected = (["Calc/Extra.cs{45..90}", "Calc/Model.Generated.cs{45..79}"] + ([numbers] if numbers else [])
                            + ["!Calc/Numbers.cs" + exclusion])
                self.assertEqual(self.resolve()[2]["targets"], expected)

    def test_ranged_exclusions_reach_stryker_net_as_they_are(self):
        self.change("Numbers.cs", "Extra.cs")
        self.default("Calc/**/*.cs", "!Calc/Numbers.cs{170..180}")
        self.config({"stryker-config": {"mutate": ["**/*.cs", "!Extra.cs{50..60}"]}})
        self.assertEqual(self.mutate_argv(), ["/work/repo/Calc/Extra.cs{45..90}", "/work/repo/Calc/Numbers.cs{167..187}",
                                              "!/work/repo/Calc/Numbers.cs{170..180}", "!Extra.cs{50..60}"])
        from progon import script
        options, narrowing = cli._parse_run_args(["--split", "2", "--profile", str(self.profile)])
        profile, tool, selection, since = self.resolve("--split", "2")
        parts = cli._plan(load_config(), profile, tool, selection, options, narrowing, since).selections
        self.assertEqual(len(parts), 2)
        positives = []
        for part in parts:
            argv = fragment_argv(tool.test_fragment(profile, part, script.test_context(
                profile, "stryker-net", script.Paths(repo="/work/repo", results="/out", scratch="/w"))))
            mutate = [argv[i + 1] for i, a in enumerate(argv) if a == "--mutate"]
            self.assertIn("!/work/repo/Calc/Numbers.cs{170..180}", mutate)
            self.assertIn("!Extra.cs{50..60}", mutate)
            positives += [m for m in mutate if not m.startswith("!")]
        self.assertEqual(sorted(positives), ["/work/repo/Calc/Extra.cs{45..90}", "/work/repo/Calc/Numbers.cs{167..187}"])

    def test_the_configs_ranged_exclusion_is_passed_on_and_drops_only_what_it_holds_whole(self):
        self.change("Numbers.cs")
        for mutate, targets in ((["Numbers.cs", "!Numbers.cs{170..180}"], ["Calc/Numbers.cs{167..187}"]),
                                (["**/*.cs", "!/work/repo/Calc/Numbers.cs{100..200}"], None),
                                (["**/*.cs", "!Numbers.cs{160..175}", "!Numbers.cs{175..190}"],
                                 ["Calc/Numbers.cs{167..187}"])):  # covered by two together, by neither alone
            with self.subTest(mutate=mutate):
                self.config({"stryker-config": {"mutate": mutate}})
                if targets is None:
                    self.assertIn(NOTHING, self.run_()[1])
                    continue
                _, _, selection, _ = self.resolve()
                self.assertEqual(selection["targets"], targets)
                self.assertEqual(selection["since"]["passthrough"], [p for p in mutate if p.startswith("!")])

    def test_ranged_includes_cut_the_spans_on_both_paths_stryker_net_matches(self):
        self.change("Numbers.cs", "Extra.cs")  # Numbers.cs line 11: 167..187; Extra.cs line 5: 45..90
        for mutate, targets in (
                (["/work/repo/Calc/Numbers.cs{150..175}"], ["Calc/Numbers.cs{167..175}"]),  # cut on the left
                (["Numbers.cs{175..300}"], ["Calc/Numbers.cs{175..187}"]),  # cut on the right
                (["Numbers.cs{160..170}{180..190}"], ["Calc/Numbers.cs{167..170}{180..187}"]),  # two pieces
                (["Numbers.cs{0..167}"], None),  # touches the boundary only: nothing left
                (["Numbers.cs{0..500}", "Extra.cs{50..60}"], ["Calc/Extra.cs{50..60}", "Calc/Numbers.cs{167..187}"])):
            with self.subTest(mutate=mutate):
                self.config({"stryker-config": {"mutate": mutate}})
                if targets is None:
                    self.assertIn(NOTHING, self.run_()[1])
                else:
                    self.assertEqual(self.resolve()[2]["targets"], targets)

    def link(self, directory, project="Calc/Calc.csproj", quote='"', encoding=None):
        """`<directory>/Numbers.cs`, a copy of Calc's, compiled by `project` through `<Compile Include>`, on main; the
        feature branch changes line 11 of it."""
        (self.repo / directory).mkdir(exist_ok=True)
        (self.repo / directory / "Numbers.cs").write_text((self.repo / "Calc" / "Numbers.cs").read_text())
        csproj = self.repo / project
        relative = os.path.relpath(self.repo / directory / "Numbers.cs", csproj.parent).replace(os.sep, "/")
        text = csproj.read_text().replace(
            "</Project>", "  <ItemGroup><Compile Include=%s%s%s Link='Linked.cs' /></ItemGroup>\n</Project>"
                          % (quote, relative, quote))
        if encoding:
            csproj.write_bytes(('<?xml version="1.0" encoding="%s"?>\n' % encoding + text).encode(encoding))
        else:
            csproj.write_text(text)
        git(self.repo, "checkout", "-q", "main")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "linked")
        git(self.repo, "checkout", "-q", "feature")
        git(self.repo, "merge", "-q", "main")
        edit(self.repo / directory / "Numbers.cs", "v > hi", "hi < v")

    def mutate_argv(self, *args):
        from progon import script
        profile, tool, selection, _ = self.resolve(*args)
        argv = fragment_argv(tool.test_fragment(profile, selection, script.test_context(
            profile, "stryker-net", script.Paths(repo="/work/repo", results="/out", scratch="/w"))))
        return [argv[i + 1] for i, a in enumerate(argv) if a == "--mutate"]

    def test_which_project_compiles_a_file_is_stryker_nets(self):
        # A file of no project's directory, compiled by Calc through <Compile Include="../Shared/Numbers.cs">.
        self.link("Shared")
        self.assertEqual(self.resolve()[2]["targets"], ["Shared/Numbers.cs{167..187}"])
        self.assertEqual(self.resolve("--since", "main")[2]["targets"], ["Shared/Numbers.cs{167..187}"])
        self.assertEqual(self.resolve("--since", "main", "Shared/Numbers.cs")[2]["targets"],
                         ["Shared/Numbers.cs{167..187}"])
        # Stryker.NET knows the linked file by the compiling project's path joined with `../`: the span goes in that
        # form, the form of the project that includes it (not of every project).
        self.assertEqual(self.mutate_argv(), ["/work/repo/Calc/../Shared/Numbers.cs{167..187}"])
        profile, tool, selection, _ = self.resolve()
        # ... and its mutants are reported under the file's own path.
        import json
        report = self.root / "report" / "stryker" / "reports"
        report.mkdir(parents=True)
        (report / "mutation-report.json").write_text(json.dumps({"schemaVersion": "1", "files": {
            "/work/repo/Calc/../Shared/Numbers.cs": {"language": "cs", "source": "", "mutants": [
                {"id": "1", "mutatorName": "Equality", "status": "Killed", "location": {"start": {"line": 11,
                                                                                                "column": 13}}}]}}}))
        _, _, collected = tool.collect(self.root / "report", profile.options, selection)
        self.assertEqual([m["file"] for m in collected["mutants"]], ["Shared/Numbers.cs"])
        # The config's mutate, as Stryker.NET matches it for the compiling project: from Calc (`../Shared/...`) or its
        # full path in Calc's form (`/work/repo/Calc/../Shared/...`); the normalized full path is not it.
        for mutate, taken in ((["../Shared/*.cs"], True), (["/work/repo/Calc/../Shared/*.cs"], True),
                              (["/work/repo/Shared/*.cs"], False), (["Calc/*.cs"], False),
                              (["/work/repo/Calc.Tests/../Shared/Numbers.cs{160..200}"], False),
                              (["**/*.cs", "!/work/repo/Shared/Numbers.cs"], True),
                              (["**/*.cs", "!/work/repo/Calc/../Shared/Numbers.cs"], False)):
            with self.subTest(mutate=mutate):
                self.config({"stryker-config": {"mutate": mutate}})
                self.assertEqual(NOTHING in self.run_()[1], not taken)

    def test_a_file_linked_from_another_projects_directory(self):
        # In the test project's directory (the test project leaves it out) and in another product's directory.
        for directory, own in (("Calc.Tests", None), ("Aux", "Aux/Aux.csproj")):
            with self.subTest(directory=directory):
                if own:
                    (self.repo / "Aux").mkdir(exist_ok=True)
                    (self.repo / own).write_text("<Project Sdk=\"Microsoft.NET.Sdk\">\n</Project>\n")
                self.link(directory)
                self.assertEqual(self.resolve()[2]["targets"], ["%s/Numbers.cs{167..187}" % directory])
                expected = ["/work/repo/Calc/../%s/Numbers.cs{167..187}" % directory]
                if own:
                    expected.insert(0, "/work/repo/Aux/Numbers.cs{167..187}")  # its own project's form too
                self.assertEqual(self.mutate_argv(), expected)
                self.assertEqual(self.mutate_argv("--since", "main"), expected)
                git(self.repo, "reset", "-q", "--hard", "main")  # this throwaway repository, back to main's lines
        # A test file no product includes is still left out.
        self.change("NumbersTests.cs")
        self.assertIn(NOTHING, self.run_()[1])

    def test_project_files_are_read_as_xml(self):
        # The test project's directory, a file the product includes: single quotes, a UTF-16 project file.
        for quote, encoding in (("'", None), ('"', "utf-16")):
            with self.subTest(quote=quote, encoding=encoding):
                self.link("Calc.Tests", quote=quote, encoding=encoding)
                self.assertEqual(self.mutate_argv(), ["/work/repo/Calc/../Calc.Tests/Numbers.cs{167..187}"])
                git(self.repo, "reset", "-q", "--hard", "main")  # this throwaway repository, back to main's lines

    def test_another_projects_include_is_an_msbuild_item(self):
        # `[z-a]` is a literal part of a file name in MSBuild, not a range; it must not stop the plan of Numbers.cs.
        (self.repo / "Tools").mkdir()
        (self.repo / "Tools" / "Worker.csproj").write_text(
            '<Project Sdk="Microsoft.NET.Sdk"><ItemGroup><Compile Include="Example[z-a].cs;Other%3B.cs" />'
            "</ItemGroup></Project>\n")
        self.change("Numbers.cs")
        self.assertEqual(self.mutate_argv(), ["/work/repo/Calc/Numbers.cs{167..187}"])

    def test_one_path_two_projects_know_takes_the_spans_of_both(self):
        # Calc/Plugin/Plugin.csproj owns Calc/Plugin/Numbers.cs, and Calc.csproj includes it as `Plugin/Numbers.cs`:
        # one path string, two names. Each name's ranged include keeps its own part of the changed line (167..187).
        (self.repo / "Calc" / "Plugin").mkdir()
        (self.repo / "Calc" / "Plugin" / "Plugin.csproj").write_text("<Project Sdk=\"Microsoft.NET.Sdk\">\n</Project>\n")
        self.link("Calc/Plugin")
        self.config({"stryker-config": {"mutate": ["Numbers.cs{160..175}", "Plugin/Numbers.cs{180..190}"]}})
        self.assertEqual(self.mutate_argv(), ["/work/repo/Calc/Plugin/Numbers.cs{167..175}{180..187}"])

    def test_a_path_with_glob_characters_is_matched_literally(self):
        (self.repo / "Calc" / "Odd[1].cs").write_text((self.repo / "Calc" / "Extra.cs").read_text())
        self.assertEqual(self.mutate_argv(), ["/work/repo/Calc/Odd[[]1[]].cs{0..92}"])

    def test_compile_items_progon_cannot_tell_keep_every_form_and_say_so(self):
        self.link("Shared")
        cases = (("Directory.Build.props", '<Project><ItemGroup><Compile Include="Shared/Numbers.cs" /></ItemGroup>'
                                           "</Project>\n"),
                 ("Tools/Broken.csproj", "<Project><ItemGroup>\n"))
        for name, text in cases:
            with self.subTest(name=name):
                (self.repo / name).parent.mkdir(exist_ok=True)
                (self.repo / name).write_text(text)
                profile, tool, selection, _ = self.resolve()
                forms = self.mutate_argv()
                self.assertIn("/work/repo/Calc/../Shared/Numbers.cs{167..187}", forms)
                self.assertIn("/work/repo/Calc.Tests/../Shared/Numbers.cs{167..187}", forms)
                self.assertIn(name, selection["since"]["notes"][0])
                (self.repo / name).unlink()
        # A test project's own file is then a candidate too (Stryker.NET leaves it).
        (self.repo / "Directory.Build.props").write_text(cases[0][1])
        git(self.repo, "reset", "-q", "--hard", "main")
        (self.repo / "Directory.Build.props").write_text(cases[0][1])
        self.change("NumbersTests.cs")
        self.assertNotIn(NOTHING, self.run_()[1])

    def test_one_projects_include_and_the_profiles_exclusion_in_every_form(self):
        self.link("Shared")
        (self.repo / "Tools" / "Worker").mkdir(parents=True)
        (self.repo / "Tools" / "Worker" / "Worker.csproj").write_text("<Project Sdk=\"Microsoft.NET.Sdk\">\n</Project>\n")
        # `../../Shared/...` is the file from Tools/Worker, which does not compile it; from Calc it is `../Shared/...`.
        self.config({"stryker-config": {"mutate": ["../../Shared/Numbers.cs"]}})
        self.assertIn(NOTHING, self.run_()[1])
        (self.repo / "Calc.Tests" / "stryker-config.json").unlink()
        # The profile's ranged exclusion goes in the compiling project's form as well, with its own spans.
        self.default("Shared/**/*.cs", "!Shared/Numbers.cs{170..180}")
        self.assertEqual(self.mutate_argv(), ["/work/repo/Calc/../Shared/Numbers.cs{167..187}",
                                              "!/work/repo/Shared/Numbers.cs{170..180}",
                                              "!/work/repo/Calc/../Shared/Numbers.cs{170..180}"])

    def test_a_new_utf16_file_is_one_span_of_its_whole_text(self):
        for ending, last, encoding, end in (("\n", "\n", "utf-16", 46), ("\r\n", "\r\n", "utf-16", 48),
                                            ("\n", "", "utf-16", 45), ("\n", "\n", "utf-32", 46),
                                            ("\n", "", "utf-32", 45)):
            with self.subTest(ending=repr(ending), last=repr(last), encoding=encoding):
                text = "namespace Calc;%spublic static class Added { }%s" % (ending, last)
                (self.repo / "Calc" / "Added.cs").write_bytes(text.encode(encoding))  # LE with a byte order mark
                self.assertEqual(self.resolve()[2]["targets"], ["Calc/Added.cs{0..%d}" % end])

    def test_two_projects_in_one_directory_leave_the_choice_to_stryker_net(self):
        # A test project next to the product's in one directory: their files cannot be told apart, both are kept.
        (self.repo / "Calc" / "Calc.Tests.csproj").write_text("<Project/>\n")
        self.profile.write_text(self.profile.read_text().replace('workdir = "Calc.Tests"', 'workdir = "Calc"'))
        self.config({"stryker-config": {"test-projects": ["Calc.Tests.csproj"]}}, directory="Calc")
        self.change("Numbers.cs")
        self.assertEqual(self.resolve()[2]["targets"], ["Calc/Numbers.cs{167..187}"])
        # Alone in its directory a test project's files are left out: only a test changed is nothing to mutate.
        edit(self.repo / "Calc" / "Numbers.cs", "hi < v", "v > hi")
        (self.repo / "Calc" / "Calc.Tests.csproj").unlink()
        (self.repo / "Calc" / "stryker-config.json").unlink()
        self.profile.write_text(self.profile.read_text().replace('workdir = "Calc"', 'workdir = "Calc.Tests"'))
        self.change("NumbersTests.cs")
        self.assertIn(NOTHING, self.run_()[1])

    def test_test_project_and_config_file_belong_in_args(self):
        text = self.profile.read_text()  # each case starts from it, also after a failed one
        self.addCleanup(self.profile.write_text, text)
        for value in ('"--config-file", "custom.json"', '"-f:custom.json"', '"--test-project=X.csproj"',
                      '"-tp", "X.csproj"'):
            with self.subTest(value=value):
                self.profile.write_text(text.replace("[kind.mutation.options]\n",
                                                     '[kind.mutation.options]\ncommand = ["dotnet", "stryker", %s]\n'
                                                     % value))
                code, out, err = self.check("--full")
                self.assertEqual(code, EXIT_USAGE)
                self.assertIn("options.args", out + err)
                self.profile.write_text(text)

    def test_a_config_that_cannot_be_read_is_refused(self):
        import pathlib
        self.change("Numbers.cs")
        self.config({"stryker-config": {}})
        real = pathlib.Path.read_text

        def refusing(path, *args, **kwargs):
            if path.name == "stryker-config.json":
                raise PermissionError(13, "Permission denied", str(path))
            return real(path, *args, **kwargs)
        with mock.patch.object(pathlib.Path, "read_text", refusing):
            code, out, err = self.run_("Calc/Numbers.cs")
        self.assertEqual(code, EXIT_USAGE)
        self.assertIn("stryker-config.json", out + err)  # the file is named; the system's reason is not checked

    def test_mutate_in_the_args_is_refused_where_progon_chooses_the_files(self):
        original = self.profile.read_text()  # each case starts from it, also after a failed one
        self.addCleanup(self.profile.write_text, original)
        self.change("Numbers.cs")
        for key, value in (("args", '["--mutate", "**/Extra.cs"]'), ("args", '["-m:**/Extra.cs"]'),
                           ("command", '["dotnet", "stryker", "--mutate=**/Extra.cs"]')):
            with self.subTest(key=key, value=value):
                text = original
                self.profile.write_text(text.replace("[kind.mutation.options]\n",
                                                     "[kind.mutation.options]\n%s = %s\n" % (key, value)))
                for args in ([], ["--since", "main"], ["Calc/Numbers.cs"]):
                    code, out, err = self.run_(*args)
                    self.assertEqual(code, EXIT_USAGE, args)
                    self.assertIn("--mutate", err)
                git(self.repo, "stash", "-q")  # a clean tree: the conflict is refused before "nothing to mutate"
                self.assertEqual(self.run_()[0], EXIT_USAGE)
                git(self.repo, "stash", "pop", "-q")
                self.assertEqual(self.check("--full")[0], 0)  # --full takes the profile's own --mutate
                self.profile.write_text(text)

    def test_since_and_baseline_of_the_args_are_progons(self):
        original = self.profile.read_text()  # each case starts from it, also after a failed one
        self.addCleanup(self.profile.write_text, original)
        for value in ('["--since:main"]', '["--with-baseline"]', '["--with-baseline:main"]'):
            with self.subTest(value=value):
                text = original
                self.profile.write_text(text.replace("[kind.mutation.options]\n",
                                                     "[kind.mutation.options]\nargs = %s\n" % value))
                self.assertEqual(self.check("--full")[0], EXIT_USAGE)
                self.profile.write_text(text)

    def test_the_configs_mutate_is_matched_as_stryker_net_matches_it(self):
        self.change("Numbers.cs", "Extra.cs")
        # Relative to the project Calc/ (Calc/Calc.csproj): `Extra.cs` matches, `Calc/*.cs` matches neither the full
        # path nor the project's one.
        self.config({"stryker-config": {"mutate": ["Calc/*.cs", "Extra.cs"]}})
        self.assertEqual(self.resolve()[2]["targets"], ["Calc/Extra.cs{45..90}"])
        # A project-relative include with spans keeps only its part of the changed lines (line 11: 167..187).
        self.config({"stryker-config": {"mutate": ["Numbers.cs{160..175}", "**/*.cs{0..0}"]}})
        self.assertEqual(self.resolve()[2]["targets"], ["Calc/Numbers.cs{167..175}"])

    def test_a_file_out_of_scope_is_not_read(self):
        self.change("Numbers.cs")
        generated = self.repo / "Calc" / "Model.Generated.cs"
        generated.write_bytes(generated.read_bytes() + b"// \xff not text\n")
        self.config({"stryker-config": {"mutate": ["**/*.cs", "!**/*.Generated.cs"]}})
        self.assertEqual(self.resolve()[2]["targets"], ["Calc/Numbers.cs{167..187}"])
        self.config({"stryker-config": {"mutate": ["**/*.cs"]}})
        self.assertEqual(self.check()[0], EXIT_USAGE)  # in scope now: its lines cannot be spans

    def test_every_form_of_the_config_file_option(self):
        original = self.profile.read_text()  # each case starts from it, also after a failed one
        self.addCleanup(self.profile.write_text, original)
        from progon import orchestrate
        self.change("Numbers.cs")
        self.config({"stryker-config": {"since": {"target": "main"}}}, name="custom.json")
        for form in ('"--config-file:custom.json"', '"--config-file=custom.json"', '"-f", "custom.json"',
                     '"--config-file", "/work/repo/Calc.Tests/custom.json"'):
            with self.subTest(form=form):
                text = original
                self.profile.write_text(text.replace("[kind.mutation.options]\n",
                                                     "[kind.mutation.options]\nargs = [%s]\n" % form))
                profile, tool, selection, _ = self.resolve("--full")
                run_dir = orchestrate.prepare(load_config(), profile, tool, selection, {})
                import json
                sent = json.loads((run_dir / "src" / ".progon-run" / "stryker-no-since.json").read_text())
                self.assertIs(sent["stryker-config"]["since"]["enabled"], False)
                # The one config Stryker.NET is given is progon's copy: the form of the args is gone from argv.
                from progon import script
                argv = fragment_argv(tool.test_fragment(profile, selection, script.test_context(
                    profile, "stryker-net", script.Paths(repo="/work/repo", results="/out", scratch="/w"))))
                given = [a for a in argv if a in ("--config-file", "-f")
                         or a.startswith(("--config-file:", "--config-file=", "-f:", "-f="))]
                self.assertEqual(given, ["--config-file"])
                self.assertEqual(argv[argv.index("--config-file") + 1], "/work/repo/.progon-run/stryker-no-since.json")
                self.profile.write_text(text)
        text = self.profile.read_text()
        self.profile.write_text(text.replace("[kind.mutation.options]\n",
                                             '[kind.mutation.options]\nargs = ["--config-file", "missing.json"]\n'))
        self.assertEqual(self.check("--full")[0], EXIT_USAGE)
        self.profile.write_text(text)

    def test_the_command_lines_test_projects_replace_the_configs(self):
        self.change("Numbers.cs", "NumbersTests.cs")
        self.profile.write_text(self.profile.read_text().replace('workdir = "Calc.Tests"', 'workdir = "."').replace(
            "[kind.mutation.options]\n",
            '[kind.mutation.options]\nargs = ["--test-project:Calc.Tests/Calc.Tests.csproj"]\n'))
        self.config({"stryker-config": {"test-projects": ["Calc/Calc.csproj"]}}, directory=".")  # stale, overridden
        self.assertEqual(self.resolve()[2]["targets"], ["Calc/Numbers.cs{167..187}"])
        # Every value of every form counts: a second test project's changed file is no product's either.
        (self.repo / "Other.Tests").mkdir()
        (self.repo / "Other.Tests" / "Other.Tests.csproj").write_text("<Project/>\n")
        (self.repo / "Other.Tests" / "OtherTests.cs").write_text("class OtherTests {}\n")
        for forms in ('"-tp", "Calc.Tests/Calc.Tests.csproj", "--test-project=Other.Tests/Other.Tests.csproj"',
                      '"--test-project:Calc.Tests", "-tp=/work/repo/Other.Tests/Other.Tests.csproj"'):
            with self.subTest(forms=forms):
                self.profile.write_text(re.sub(r"args = \[.*\]", "args = [%s]" % forms, self.profile.read_text()))
                self.assertEqual(self.resolve()[2]["targets"], ["Calc/Numbers.cs{167..187}"])

    def test_a_test_project_at_the_root_takes_only_its_own_files(self):
        self.change("Numbers.cs")
        (self.repo / "Root.Tests.csproj").write_text("<Project/>\n")
        self.profile.write_text(self.profile.read_text().replace('workdir = "Calc.Tests"', 'workdir = "."'))
        self.config({"stryker-config": {"test-projects": ["Root.Tests.csproj"]}}, directory=".")
        (self.repo / "RootTests.cs").write_text("class RootTests {}\n")  # the root test project's own file, changed
        self.assertEqual(self.resolve()[2]["targets"], ["Calc/Numbers.cs{167..187}"])

    def test_a_yaml_config_is_refused_in_every_run(self):
        self.change("Numbers.cs")
        self.config("stryker-config:\n  baseline:\n    provider: Disk\n", name="stryker-config.yml")
        with mock.patch("progon.orchestrate.supervise", return_value=0), \
                mock.patch("progon.cli.auto_update", return_value=None), \
                mock.patch("progon.server.local_transport", return_value=object()):
            for args in (["Calc/Numbers.cs"], ["--since", "main", "Calc/Numbers.cs"], []):
                with self.subTest(args=args):
                    code, out, err = self.run_(*args)
                    self.assertEqual(code, EXIT_USAGE)
                    self.assertIn("stryker-config.yml", out + err)

    def test_a_yaml_config_in_the_products_directory_is_refused_not_nothing_to_mutate(self):
        self.change("Numbers.cs")
        self.profile.write_text(self.profile.read_text().replace('workdir = "Calc.Tests"', 'workdir = "Calc"'))
        self.config("stryker-config:\n  test-projects:\n    - ../Calc.Tests/Calc.Tests.csproj\n",
                    name="stryker-config.yml", directory="Calc")
        code, out, err = self.run_()
        self.assertEqual(code, EXIT_USAGE)
        self.assertNotIn(NOTHING, out)


def load_config_profile(case, kind):
    from progon.profile import load_profile
    return load_profile(case.profile, kind)


def fragment_argv(fragment):
    import shlex
    for line in fragment.splitlines():
        if "--concurrency" in line:
            return shlex.split(line.strip("{} ;").split(" 2>&1")[0])
    raise AssertionError(fragment)


class StateOnlyForBaselineTest(ModeCase):
    """The kept state is restored and kept again only by a full run that asks for it (`--full --baseline`, or
    `--full` with `options.baseline = true`); every other run neither reads nor updates it. The kept files are the
    real ones of fixtures/mutation/state/ (see test_prune_state), with a Timeout (gomutants: TIMED OUT and NOT VIABLE)
    added to a copy of a Killed result; what the run is sent holds only Killed and Timeout results."""

    STATE = {"gomutants": "gomutants-cache.json", "stryker-js": "stryker-incremental.json",
             "stryker-net": "stryker-net-baseline.json"}
    TARGETS = {"gomutants": "./calc", "stryker-js": "src/numbers.js", "stryker-net": "Calc/Numbers.cs"}
    # adapter: (a Killed result, a dropped result, results dropped from the kept file)
    CHOSEN = {"gomutants": (("calc.go", 5, 7, "CONDITIONALS_NEGATION", ">="),
                            ("calc.go", 5, 7, "CONDITIONALS_BOUNDARY", "<="), 13),
              "stryker-js": (("src/extra.js", "0"), ("src/numbers.js", "5"), 5),
              "stryker-net": (("Extra.cs", "1"), ("Numbers.cs", "4"), 8)}

    def rewritten(self, adapter):
        """A state file as a finished run rewrote it, of its tool's own shape and of no result (the run's report lists
        none): gomutants' cache of no entry, a mutation-testing-elements file of no file."""
        import json
        if adapter != "gomutants":
            return b'{"files": {}}'
        document = json.loads((Path(__file__).parent / "fixtures" / "mutation" / "state" / self.STATE[adapter])
                              .read_text())
        document["entries"] = []
        return json.dumps(document).encode()

    def kept_bytes(self, adapter):
        import copy
        import json
        document = json.loads((Path(__file__).parent / "fixtures" / "mutation" / "state" / self.STATE[adapter])
                              .read_text())
        if adapter == "gomutants":
            killed = next(e for e in document["entries"] if e["status"] == "KILLED")
            document["entries"] += [dict(copy.deepcopy(killed), status="TIMED OUT", col=90),
                                    dict(copy.deepcopy(killed), status="NOT VIABLE", col=91)]
        else:
            entry = next(iter(document["files"].values()))
            killed = next(m for m in entry["mutants"] if m["status"] == "Killed")
            entry["mutants"].append(dict(copy.deepcopy(killed), id="kept-timeout", status="Timeout"))
        return json.dumps(document).encode()

    def result_list(self, adapter, document):
        """[(identity, status)] of the results in a sent or kept file, in order, repeats kept."""
        if adapter == "gomutants":
            return [((e["rel_file"], e["line"], e["col"], e["type"], e["replacement"]), e["status"])
                    for e in document["entries"]]
        return [((f.rsplit("/", 1)[-1] if adapter == "stryker-net" else f, m["id"]), m["status"])
                for f, info in document["files"].items() for m in info["mutants"]]

    def results(self, adapter, document):
        return dict(self.result_list(adapter, document))

    METADATA = {"gomutants": ("schema_version", "go_module", "tool_version", "go_toolchain", "coverage_key",
                              "coverage_profile"),
                "stryker-js": ("schemaVersion", "thresholds", "projectRoot"),
                "stryker-net": ("schemaVersion", "thresholds", "projectRoot")}

    def keep(self, adapter, data):
        kept = Path(os.environ["PROGON_HOME"]) / "state" / "demo" / "mutation"
        kept.mkdir(parents=True, exist_ok=True)
        (kept / self.STATE[adapter]).write_bytes(data)

    def kept(self, adapter):
        return (Path(os.environ["PROGON_HOME"]) / "state" / "demo" / "mutation" / self.STATE[adapter]).read_bytes()

    def run_and_keep(self, adapter, *args):
        """Prepare the run as the command line resolves it, then end it as a finished run that rewrote its state.
        Returns (plan, the sent copy as JSON or None, the run's report)."""
        import json
        from progon import model, orchestrate, store
        profile, tool, selection, _ = self.resolve(*args)
        options, _ = cli._parse_run_args(list(args))
        run_dir = orchestrate.prepare(load_config(), profile, tool, selection, options)
        kept = Path(os.environ["PROGON_HOME"]) / "state" / "demo" / "mutation" / self.STATE[adapter]
        self.kept_after_prepare = kept.read_bytes() if kept.is_file() else None  # before the run's own state is kept
        plan = store.read_json(run_dir / "plan.json")
        sent = run_dir / "src" / ".progon-run" / "state" / self.STATE[adapter]
        sent = json.loads(sent.read_text()) if sent.is_file() else None
        results = run_dir / "results"
        (results / "progon" / "state").mkdir(parents=True)
        (results / "progon" / "stages.tsv").write_text("test\tstart\t\t1\ntest\tdone\t0\t2\n")
        (results / "progon" / "state" / self.STATE[adapter]).write_bytes(self.rewritten(adapter))
        (results / "progon" / "state-manifest").mkdir()
        (results / "progon" / "state-manifest" / (self.STATE[adapter] + ".txt")).write_text("file\n")  # the runner's
        report = model.new_report({"run_id": run_dir.name, "project": "demo", "kind": "mutation"})
        report["mutation"] = {"tool": adapter, "mutants": []}
        orchestrate._keep_state(report, run_dir, plan, tool, True)
        return plan, sent, report

    def assert_used(self, adapter, args, fresh=False):
        data = self.kept_bytes(adapter)
        self.keep(adapter, data)
        plan, sent, report = self.run_and_keep(adapter, *args)
        self.assertEqual(self.kept(adapter), self.rewritten(adapter))  # what the run wrote is kept
        if fresh:
            self.assertEqual((plan["state"]["restored"], sent), ([], None))
            return
        import json
        self.assertEqual(self.kept_after_prepare, data)  # the client pruned the run's copy, never the kept file
        killed, dropped, count = self.CHOSEN[adapter]
        before_document = json.loads(data)
        allowed = ("KILLED", "TIMED OUT") if adapter == "gomutants" else ("Killed", "Timeout")
        self.assertEqual(self.result_list(adapter, sent),
                         [r for r in self.result_list(adapter, before_document) if r[1] in allowed])
        for key in self.METADATA[adapter]:
            self.assertEqual(sent.get(key), before_document.get(key), key)
        results = self.results(adapter, sent)
        self.assertEqual(sorted(set(results.values())), ["KILLED", "TIMED OUT"] if adapter == "gomutants"
                         else ["Killed", "Timeout"])
        self.assertIn(killed, results)
        self.assertNotIn(dropped, results)
        before = self.results(adapter, json.loads(data))
        self.assertEqual(len(results), len(before) - count)
        self.assertEqual({k: v for k, v in before.items() if k in results}, results)  # the same results, untouched
        self.assertEqual((plan["state"]["dropped"], report["meta"]["state"]["dropped"]), (count, count))

    def assert_unused(self, adapter, args):
        data = self.kept_bytes(adapter)
        self.keep(adapter, data)
        plan, sent, report = self.run_and_keep(adapter, *args)
        self.assertEqual((plan["state"]["files"], sent, "state" in report["meta"]), ([], None, False))
        self.assertEqual(self.kept(adapter), data)

    def test_only_a_full_run_that_asks_uses_and_keeps_state(self):
        for adapter in self.STATE:
            for baseline_key in (False, True):
                shutil.rmtree(self.repo, ignore_errors=True)
                shutil.rmtree(Path(os.environ["PROGON_HOME"]), ignore_errors=True)
                self.sample(adapter, "baseline = true" if baseline_key else "")
                self.feature(adapter)
                target = self.TARGETS[adapter]
                for args in ([], ["--since", "main"], [target], ["--full", target]) + (() if baseline_key
                                                                                       else (["--full"],)):
                    with self.subTest(adapter=adapter, key=baseline_key, args=args):
                        self.assert_unused(adapter, args)
                used = (["--full"],) if baseline_key else (["--full", "--baseline"],)
                for args in used:
                    with self.subTest(adapter=adapter, key=baseline_key, args=args):
                        self.assert_used(adapter, args)
                with self.subTest(adapter=adapter, key=baseline_key, args="--fresh"):
                    self.assert_used(adapter, ["--full", "--baseline", "--fresh"], fresh=True)

    def test_a_ranged_target_after_a_full_run_gets_no_kept_results(self):
        # The kept StrykerJS incremental file of a full run holds results of the whole file; a run of a range of it
        # must measure that range alone, not take the file's kept results.
        from progon import script
        self.sample("stryker-js")
        self.keep("stryker-js", self.kept_bytes("stryker-js"))
        from progon import orchestrate, store
        args = ["src/numbers.js:11-19"]
        profile, tool, selection, _ = self.resolve(*args)
        run_dir = orchestrate.prepare(load_config(), profile, tool, selection, cli._parse_run_args(args)[0])
        self.assertFalse((run_dir / "src" / ".progon-run" / "state").exists())  # nothing of the kept state is sent
        self.assertFalse((store.read_json(run_dir / "plan.json").get("state") or {}).get("files"))
        paths = script.Paths(repo="/r", results="/out", scratch="/w")
        argv = fragment_argv(tool.test_fragment(profile, selection, script.test_context(profile, "stryker-js",
                                                                                         paths)))
        self.assertEqual(argv[argv.index("--mutate") + 1], "src/numbers.js:11-19")
        self.assertEqual(argv[argv.index("--incrementalFile") + 1], "/w/stryker-incremental-unused.json")

    def test_the_run_says_how_many_kept_results_it_dropped(self):
        from progon import orchestrate

        class Refusing:
            def run(self, host, argv, stdin=None, stdout=None, timeout=60, interrupt=None):
                raise OSError("no VM in this test")

        self.sample("stryker-js")
        self.keep("stryker-js", self.kept_bytes("stryker-js"))
        profile, tool, selection, _ = self.resolve("--full", "--baseline")
        run_dir = orchestrate.prepare(load_config(), profile, tool, selection, {"full": True, "baseline": True})
        lines = []
        orchestrate.supervise(load_config(), run_dir, lambda line, **_: lines.append(line), transport=Refusing())
        reuse = [line for line in lines if line.startswith("incremental state:")]
        self.assertEqual(len(reuse), 1, lines)
        self.assertIn(" 5 ", reuse[0])  # the five survivors of the kept file, dropped before the run
        import json
        written = json.loads((run_dir / "report.json").read_text())  # the report as the run wrote it at the end
        self.assertEqual(written["meta"]["state"]["dropped"], 5)

    def test_incremental_false_keeps_options_baseline_off_and_refuses_the_flag(self):
        self.sample("gomutants", "baseline = true")
        self.profile.write_text(self.profile.read_text().replace('adapter = "gomutants"', 'adapter = "gomutants"\n'
                                                                                          'incremental = false'))
        self.feature("gomutants")
        self.assert_unused("gomutants", ["--full"])
        self.assertEqual(self.check("--full", "--baseline")[0], EXIT_USAGE)

    def test_a_kept_file_that_is_not_json_or_not_of_the_tools_shape_is_neither_sent_nor_restored(self):
        cases = {"gomutants": (b'{"entries": [cut off', b'[1, 2]', b'{"entries": {}}'),
                 "stryker-js": (b'{"files": [{}]}', b'[]', b'{"files": {"a.js": {}}}'),
                 "stryker-net": (b'{"files": {"a.cs": []}}', b'{"files": {"a.cs": {}}}')}
        for adapter, contents in cases.items():
            shutil.rmtree(self.repo, ignore_errors=True)
            self.sample(adapter)
            for data in contents:
                with self.subTest(adapter=adapter, data=data):
                    self.keep(adapter, data)
                    plan, sent, _ = self.run_and_keep(adapter, "--full", "--baseline")
                    self.assertEqual((plan["state"]["restored"], sent), ([], None))

    def test_cosmic_ray_restores_its_session_only_with_baseline_and_runs_its_baseline_test_run_always(self):
        import json
        from progon import orchestrate, script, state
        from tests.test_cosmic_ray_adapter import FAKE_CONFIG, STUB
        fixture = Path(__file__).parent / "fixtures" / "mutation" / "cosmic-ray"
        self.sample("cosmic-ray")
        kept = Path(os.environ["PROGON_HOME"]) / "state" / "demo" / "mutation"
        pair = "cosmic-ray-state"
        seed = self.root / "seed"
        (seed / pair).mkdir(parents=True)
        for name in ("cosmic-ray-session.sqlite", "cosmic-ray-files.json"):
            shutil.copyfile(fixture / name, seed / pair / name)
        state.save(seed, [pair + "/"], kept)
        tools = self.root / "tools"
        (tools / "bin").mkdir(parents=True)
        (tools / "lib" / "cosmic_ray").mkdir(parents=True)
        (tools / "lib" / "cosmic_ray" / "__init__.py").write_text("")
        (tools / "lib" / "cosmic_ray" / "config.py").write_text(FAKE_CONFIG)
        (tools / "bin" / "cosmic-ray").write_text(STUB)
        (tools / "bin" / "cosmic-ray").chmod(0o755)
        for args, baseline in ((["--full", "--baseline"], True), (["--full"], False)):
            with self.subTest(args=args):
                profile, tool, selection, _ = self.resolve(*args)
                options, _ = cli._parse_run_args(args)
                run_dir = orchestrate.prepare(load_config(), profile, tool, selection, options)
                src = run_dir / "src"
                sent = src / ".progon-run" / "state" / pair
                for name in ("cosmic-ray-session.sqlite", "cosmic-ray-files.json"):
                    same = (sent / name).is_file() and (sent / name).read_bytes() == (seed / pair / name).read_bytes()
                    self.assertEqual(same, baseline, name)
                self.assertEqual((src / ".progon-run" / "cosmic-ray-settings.json").is_file(), baseline)
                # The fragment as the runner runs it, with `cosmic-ray` stubbed at the process boundary.
                work = self.root / ("work-" + "-".join(args))
                for name in ("W", "P", "results/progon", "state"):
                    (work / name).mkdir(parents=True)
                state_dir = None
                if baseline:
                    state_dir = str(work / "state")
                    shutil.copytree(sent, work / "state" / pair)
                paths = script.Paths(repo=str(src), results=str(work / "results"), scratch=str(work / "W"))
                ctx = script.test_context(profile, "cosmic-ray", paths, state_dir=state_dir)
                fragment = tool.test_fragment(profile, selection, ctx)
                log = self.root / ("log-" + "-".join(args))
                env = dict(os.environ, PATH="%s:%s" % (tools / "bin", os.environ["PATH"]),
                           PYTHONPATH=str(tools / "lib"), STUB_LOG=str(log),
                           STUB_BASELINE=json.dumps(json.loads((fixture / "baseline.jsonl").read_text())))
                # the runner's own functions the fragment uses: progon_tool
                subprocess.run(["sh", "-c", "set -u; W=%s; P=%s\n%s\ncd %s\n%s" % (
                                   work / "W", work / "P", "\n".join(script.PROGON_TOOL), src, fragment)],
                               env=env, capture_output=True, timeout=60, check=True)
                calls = log.read_text().split()
                self.assertEqual(calls[:2], ["baseline", "dump"])  # the tests without a mutation, in both runs
                self.assertEqual((work / "W" / "cosmic-ray-files.json").is_file(), baseline)  # the fingerprint

    def test_cosmic_ray_carries_the_kept_killed_results_into_the_new_session_only_with_baseline(self):
        import json
        import sqlite3
        from progon import orchestrate, script, state
        from progon.adapters import cosmic_ray_run
        from tests.test_cosmic_ray_adapter import FAKE_CONFIG
        fixture = Path(__file__).parent / "fixtures" / "mutation" / "cosmic-ray"
        self.sample("cosmic-ray")
        # The session `cosmic-ray init` makes: the kept session's mutations under new job ids, without results.
        fresh = self.root / "init.sqlite"
        shutil.copyfile(fixture / "cosmic-ray-session.sqlite", fresh)
        with sqlite3.connect(fresh) as connection:
            connection.execute("delete from work_results")
            for (job,) in connection.execute("select job_id from work_items").fetchall():
                connection.execute("update mutation_specs set job_id = ? where job_id = ?", ("new-" + job, job))
                connection.execute("update work_items set job_id = ? where job_id = ?", ("new-" + job, job))
        query = ("select s.start_pos_row, s.operator_name, r.test_outcome from work_results r "
                 "join mutation_specs s on s.job_id = r.job_id")
        with sqlite3.connect(fixture / "cosmic-ray-session.sqlite") as connection:
            kept_killed = sorted(r for r in connection.execute(query) if r[2] == "KILLED")
            survived = next(r for r in connection.execute(query) if r[2] == "SURVIVED")
        self.assertTrue(kept_killed)
        tools = self.root / "tools"
        (tools / "bin").mkdir(parents=True)
        (tools / "lib" / "cosmic_ray").mkdir(parents=True)
        (tools / "lib" / "cosmic_ray" / "__init__.py").write_text("")
        (tools / "lib" / "cosmic_ray" / "config.py").write_text(FAKE_CONFIG)
        pending = ("select s.start_pos_row, s.operator_name from work_items w join mutation_specs s on s.job_id = "
                   "w.job_id where w.job_id not in (select job_id from work_results)")
        # `cosmic-ray`: init writes the fresh session; exec records the results and the pending work it finds.
        # `cosmic-ray`: init writes the fresh session; exec records the kept results and the pending work it finds,
        # then measures the pending work (a SURVIVED result for each), as the tool would.
        (tools / "measure.py").write_text(textwrap.dedent("""\
            import json, sqlite3, sys
            session, seen, query, pending = sys.argv[1:]
            c = sqlite3.connect(session)
            waiting = c.execute(pending).fetchall()
            json.dump([sorted(c.execute(query).fetchall()), sorted(waiting)], open(seen, "w"))
            jobs = [j for (j,) in c.execute("select job_id from work_items where job_id not in "
                                             "(select job_id from work_results)")]
            c.executemany("insert into work_results (worker_outcome, output, test_outcome, diff, job_id) "
                          "values ('NORMAL', '', 'SURVIVED', '', ?)", [(j,) for j in jobs])
            c.commit()
            """))
        (tools / "bin" / "cosmic-ray").write_text(
            '#!/bin/sh\nwhile [ "${1#-}" != "$1" ]; do shift; done\necho "$1" >> "$STUB_LOG"\ncase "$1" in\n'
            '  init) cp "$STUB_INIT" "$3" ;;\n'
            '  exec) python3 "$STUB_MEASURE" "$3" "$STUB_SEEN" "$STUB_QUERY" "$STUB_PENDING" ;;\n'
            '  dump) case "$2" in *baseline*) printf \'%s\\n\' "$STUB_BASELINE" ;; esac ;;\nesac\nexit 0\n')
        (tools / "bin" / "cosmic-ray").chmod(0o755)
        pair = "cosmic-ray-state"
        names = ("cosmic-ray-session.sqlite", "cosmic-ray-files.json")
        kept_dir = Path(os.environ["PROGON_HOME"]) / "state" / "demo" / "mutation"
        seed = self.root / "seed"
        (seed / pair).mkdir(parents=True)

        def run(case, args):
            """Prepare the run and execute its generated runner script with `cosmic-ray` stubbed; returns the work
            directory."""
            profile, tool, selection, _ = self.resolve(*args)
            profile.options["install"] = ""
            run_dir = orchestrate.prepare(load_config(), profile, tool, selection, cli._parse_run_args(args)[0])
            work = self.root / ("work-%s" % case)
            paths = script.Paths(repo=str(run_dir / "src"), results=str(work / "results"), scratch=str(work / "W"))
            (work / "run.sh").parent.mkdir(parents=True)
            (work / "run.sh").write_text(script.generate(profile, tool, selection, run_dir.name, "cosmic-ray",
                                                         paths=paths))
            env = dict(os.environ, PATH="%s:%s" % (tools / "bin", os.environ["PATH"]),
                       PYTHONPATH=str(tools / "lib"), STUB_LOG=str(work / "log"), STUB_INIT=str(fresh),
                       STUB_SEEN=str(work / "seen.json"), STUB_QUERY=query, STUB_PENDING=pending,
                       STUB_MEASURE=str(tools / "measure.py"),
                       STUB_BASELINE=json.dumps(json.loads((fixture / "baseline.jsonl").read_text())))
            result = subprocess.run(["sh", str(work / "run.sh")], env=env, capture_output=True, text=True,
                                    timeout=120, cwd=str(run_dir / "src"))
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            return work

        # stale: the kept state of an earlier run, its fingerprint of another version of the sources
        for name in names:
            shutil.copyfile(fixture / name, seed / pair / name)
        state.save(seed, [pair + "/"], kept_dir)
        cases = [("stale", ["--full", "--baseline"]), ("none", ["--full"]), ("legacy", ["--full", "--baseline"]),
                 ("baseline", ["--full", "--baseline"])]
        fresh_fingerprint = None
        for case, args in cases:
            with self.subTest(case=case):
                if case == "legacy":
                    # State kept as separate files could belong to two runs, even with a matching fingerprint.
                    shutil.copyfile(fixture / names[0], kept_dir / names[0])
                    (kept_dir / names[1]).write_bytes(fresh_fingerprint)
                elif case == "baseline":
                    # The kept session with the fingerprint a run of this very tree wrote (the stale run's).
                    (seed / pair / names[1]).write_bytes(fresh_fingerprint)
                    state.save(seed, [pair + "/"], kept_dir)
                work = run(case, args)
                calls = (work / "log").read_text().split()
                self.assertLess(calls.index("baseline"), calls.index("exec"))  # the run without a mutation first
                carried, waiting = [sorted(tuple(r) for r in rows) for rows in
                                    json.loads((work / "seen.json").read_text())]
                if case == "baseline":
                    self.assertEqual(carried, kept_killed)  # every kept Killed result, before exec runs anything
                else:
                    self.assertEqual(carried, [])  # another tree (stale) or no opt-in: nothing carried
                self.assertIn(tuple(survived[:2]), waiting)  # the kept survivor is measured again ...
                result_state = work / "results" / "progon" / "state"
                if case == "none":
                    self.assertFalse(result_state.exists())
                    continue
                self.assertTrue((result_state / pair / names[0]).is_file())
                with sqlite3.connect(result_state / pair / names[0]) as connection:
                    measured = connection.execute(
                        "select r.test_outcome from work_results r join mutation_specs s on s.job_id = r.job_id "
                        "where s.start_pos_row = ? and s.operator_name = ? and r.job_id like 'new-%'",
                        survived[:2]).fetchall()
                self.assertEqual(measured, [("SURVIVED",)])  # ... under its new job id, by exec
                if case == "stale":
                    fresh_fingerprint = (result_state / pair / names[1]).read_bytes()

    def test_baseline_for_mutmut_is_refused(self):
        self.sample("mutmut")
        code, out, _ = self.check("--full", "--baseline")
        self.assertEqual(code, EXIT_USAGE)
        self.assertNotIn(NOTHING, out)

    def test_the_new_options_take_only_their_types(self):
        for line in ('baseline = "false"', "baseline = 1", 'since = ""', 'since = "-x"', "since = 5"):
            with self.subTest(line=line):
                shutil.rmtree(self.repo, ignore_errors=True)
                self.sample("gomutants", line)
                code, out, err = self.check("--full")
                self.assertEqual(code, EXIT_USAGE, out + err)


if __name__ == "__main__":
    unittest.main()
