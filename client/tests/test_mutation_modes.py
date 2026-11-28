"""What a mutation run mutates, decided on the command line (progon-46).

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
from progon.errors import EXIT_TESTS_FAILED, EXIT_USAGE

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
            "stryker-net": lambda s: s["since"]["needs_patch"] and s["targets"] == [],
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
        self.assertIn("nope is not a commit", err)
        self.profile.write_text(self.profile.read_text().replace('since = "dev"', 'since = "gone"'))
        code, _, err = self.check()
        self.assertEqual(code, EXIT_USAGE)
        self.assertIn("options.since: gone is not a commit", err)

    def test_a_shallow_clone_without_the_fork_point_is_refused_not_an_empty_diff(self):
        self.sample("gomutants")
        self.feature("gomutants")
        git(self.repo, "checkout", "-q", "main")  # the clone's origin/HEAD is then main, not the branch itself
        clone = self.root / "clone"
        subprocess.run(["git", "clone", "-q", "--depth", "1", "--branch", "feature", "file://%s" % self.repo,
                        str(clone)], check=True, capture_output=True)
        git(clone, "fetch", "-q", "--depth", "1", "origin", "main:main")
        self.profile.write_text(self.profile.read_text().replace('root = "repo"', 'root = "clone"'))
        code, _, err = self.check()
        self.assertEqual(code, EXIT_USAGE)
        self.assertIn("no common ancestor", err)
        self.assertIn("--full", err)
        code, out, _ = self.run_()
        self.assertNotIn(NOTHING, out)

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
        for args, text in ((["--full", "--since", "main"], "--full mutates everything"),
                           (["--baseline"], "--baseline reuses"),
                           (["--baseline", "--since", "main"], "--baseline reuses"),
                           (["--full", "--baseline", "./calc"], "--baseline reuses")):
            with self.subTest(args=args):
                code, out, err = self.run_(*args)
                self.assertEqual(code, EXIT_USAGE)
                self.assertIn(text, err)
                self.assertNotIn(NOTHING, out)
        for flag in ("--full", "--baseline", "--since=main"):
            with self.subTest(test_kind=flag):
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    code = main(["check", "demo", "unit", "--profile", str(self.profile), flag])
                self.assertEqual(code, EXIT_USAGE)
                self.assertIn("applies to mutation adapters", err.getvalue())

    def test_baseline_is_refused_for_a_tool_without_state_and_with_incremental_off(self):
        self.profile.write_text(self.profile.read_text().replace('adapter = "gomutants"', 'adapter = "gomutants"\n'
                                                                                          'incremental = false'))
        code, _, err = self.check("--full", "--baseline")
        self.assertEqual(code, EXIT_USAGE)
        self.assertIn("incremental = false", err)

    def test_explicit_since_with_targets_keeps_its_meaning(self):
        _, _, selection, since = self.resolve("--since", "main", "./calc", "./shape")
        # gomutants: the targets' packages, with --changed-since; only ./calc has a change.
        self.assertEqual((selection["targets"], selection["since"]["files"]), (["./calc", "./shape"], ["calc/calc.go"]))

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

    def test_a_wrong_ref_or_target_keeps_its_usage_error(self):
        self.sample("gomutants")
        for args in (["--since", "nope"], ["./nope"]):
            with self.subTest(args=args):
                code, out, _ = self.run_(*args)
                self.assertEqual(code, EXIT_USAGE)
                self.assertNotIn(NOTHING, out)


class StateOnlyForBaselineTest(ModeCase):
    """The kept state is restored and kept again only by a full run that asks for it (`--full --baseline`, or
    `--full` with `options.baseline = true`); every other run neither reads nor updates it."""

    STATE = {"gomutants": "gomutants-cache.json", "stryker-js": "stryker-incremental.json",
             "stryker-net": "stryker-net-baseline.json"}
    KEPT = b'{"kept": "by an earlier run"}'

    def run_and_keep(self, adapter, *args):
        """Prepare the run as the command line resolves it, then end it as a finished run that rewrote its state."""
        from progon import model, orchestrate, store
        profile, tool, selection, _ = self.resolve(*args)
        options, _ = cli._parse_run_args(list(args))
        config = load_config()
        run_dir = orchestrate.prepare(config, profile, tool, selection, options)
        plan = store.read_json(run_dir / "plan.json")
        sent = run_dir / "src" / ".progon-run" / "state" / self.STATE[adapter]
        results = run_dir / "results"
        (results / "progon" / "state").mkdir(parents=True)
        (results / "progon" / "stages.tsv").write_text("test\tstart\t\t1\ntest\tdone\t0\t2\n")
        (results / "progon" / "state" / self.STATE[adapter]).write_bytes(b'{"rewritten": true}')
        report = model.new_report({"run_id": run_dir.name, "project": "demo", "kind": "mutation"})
        report["mutation"] = {"tool": adapter, "mutants": []}
        orchestrate._keep_state(report, run_dir, plan, True)
        return plan, sent.is_file()

    def kept(self, adapter):
        return (Path(os.environ["PROGON_HOME"]) / "state" / "demo" / "mutation" / self.STATE[adapter]).read_bytes()

    def test_only_a_full_run_with_baseline_uses_and_keeps_state(self):
        for adapter in self.STATE:
            shutil.rmtree(self.repo, ignore_errors=True)
            shutil.rmtree(Path(os.environ["PROGON_HOME"]), ignore_errors=True)
            self.sample(adapter)
            self.feature(adapter)
            kept = Path(os.environ["PROGON_HOME"]) / "state" / "demo" / "mutation"
            kept.mkdir(parents=True)
            (kept / self.STATE[adapter]).write_bytes(self.KEPT)
            target = {"gomutants": "./calc", "stryker-js": "src/numbers.js",
                      "stryker-net": "Calc/Numbers.cs"}[adapter]
            for args in ([], ["--since", "main"], [target], ["--full"]):
                with self.subTest(adapter=adapter, args=args):
                    plan, sent = self.run_and_keep(adapter, *args)
                    self.assertEqual((plan["state"]["files"], sent), ([], False))
                    self.assertEqual(self.kept(adapter), self.KEPT)
            with self.subTest(adapter=adapter, args="--full --baseline --fresh"):
                plan, sent = self.run_and_keep(adapter, "--full", "--baseline", "--fresh")
                self.assertEqual((plan["state"]["restored"], sent), ([], False))
                self.assertEqual(self.kept(adapter), b'{"rewritten": true}')
            (kept / self.STATE[adapter]).write_bytes(self.KEPT)
            with self.subTest(adapter=adapter, args="--full --baseline"):
                plan, sent = self.run_and_keep(adapter, "--full", "--baseline")
                self.assertEqual((plan["state"]["restored"], sent), ([self.STATE[adapter]], True))
                self.assertEqual(self.kept(adapter), b'{"rewritten": true}')

    def test_the_state_a_baseline_run_sends_holds_only_killed_and_timeout_results_and_the_kept_file_stays(self):
        import json
        real = Path(__file__).parent / "fixtures" / "mutation" / "state" / "stryker-incremental.json"
        self.sample("stryker-js")
        kept = Path(os.environ["PROGON_HOME"]) / "state" / "demo" / "mutation"
        kept.mkdir(parents=True)
        shutil.copyfile(real, kept / "stryker-incremental.json")
        from progon import orchestrate, store
        profile, tool, selection, _ = self.resolve("--full", "--baseline")
        run_dir = orchestrate.prepare(load_config(), profile, tool, selection, {"full": True, "baseline": True})
        sent = json.loads((run_dir / "src" / ".progon-run" / "state" / "stryker-incremental.json").read_text())
        statuses = [m["status"] for f in sent["files"].values() for m in f["mutants"]]
        self.assertEqual((statuses.count("Killed"), len(statuses)), (20, 20))  # the 5 survivors are tested again
        self.assertEqual(store.read_json(run_dir / "plan.json")["state"]["dropped"], 5)
        self.assertEqual((kept / "stryker-incremental.json").read_bytes(), real.read_bytes())

    def test_a_kept_file_that_is_not_json_is_neither_sent_nor_counted_as_restored(self):
        self.sample("gomutants")
        kept = Path(os.environ["PROGON_HOME"]) / "state" / "demo" / "mutation"
        kept.mkdir(parents=True)
        (kept / "gomutants-cache.json").write_bytes(b'{"entries": [cut off')
        plan, sent = self.run_and_keep("gomutants", "--full", "--baseline")
        self.assertEqual((plan["state"]["restored"], sent), ([], False))

    def test_options_baseline_acts_only_in_a_full_run(self):
        self.sample("gomutants", "baseline = true")
        self.feature("gomutants")
        kept = Path(os.environ["PROGON_HOME"]) / "state" / "demo" / "mutation"
        kept.mkdir(parents=True)
        (kept / self.STATE["gomutants"]).write_bytes(self.KEPT)
        plan, sent = self.run_and_keep("gomutants")
        self.assertEqual((plan["state"]["files"], sent, self.kept("gomutants")), ([], False, self.KEPT))
        plan, sent = self.run_and_keep("gomutants", "--full")
        self.assertEqual((plan["state"]["restored"], sent), (["gomutants-cache.json"], True))

    def test_baseline_for_mutmut_is_refused(self):
        self.sample("mutmut")
        code, _, err = self.check("--full", "--baseline")
        self.assertEqual(code, EXIT_USAGE)
        self.assertIn("mutmut keeps no results", err)


if __name__ == "__main__":
    unittest.main()
