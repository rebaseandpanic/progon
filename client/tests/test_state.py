"""Incremental state kept per (project, kind): into the next snapshot, and back after a run with a report.

The core treats a state file as opaque bytes, so the files here are plain
bytes; the mutation report is the real gomutants report of tests/samples/go-mutation.
"""

import os
import shlex
import shutil
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

from progon import model, script, state, store
from progon.adapters.gomutants import GomutantsAdapter
from progon.adapters.stryker_js import StrykerJsAdapter
from progon.config import Config
from progon.errors import EXIT_USAGE, ProgonError
from progon.orchestrate import _keep_state, prepare
from progon.profile import load_profile
from progon.snapshot import refuse_secret, secret_of

FIXTURES = Path(__file__).parent / "fixtures" / "mutation"
CACHE = b'{"opaque": "gomutants cache of an earlier run"}\n'

PROFILE = """
schema = 1
root = "repo"

[defaults]
adapter = "gomutants"
image = "golang:1.27"

[kind.mutation]

[kind.plain]
incremental = false

[kind.history]
incremental = false
git_history = true
"""


def git(repo, *args):
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                   check=True, capture_output=True)


@unittest.skipUnless(shutil.which("git"), "git is not installed in this environment")
class PrepareTest(unittest.TestCase):
    def setUp(self):
        self.directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.directory)
        repo = self.directory / "repo"
        repo.mkdir()
        git(repo, "init", "-q")
        (repo / "go.mod").write_text("module example.com/demo\n")
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "init")
        self.profile_file = self.directory / "demo.toml"
        self.profile_file.write_text(textwrap.dedent(PROFILE))
        self.config = Config([], None, None, "owner", self.directory / "home", [], None, "environment")
        kept = state.directory(self.config.home, "demo", "mutation")
        kept.mkdir(parents=True)
        (kept / "gomutants-cache.json").write_bytes(CACHE)

    def prepare(self, kind, **options):
        profile = load_profile(self.profile_file, kind)
        adapter = GomutantsAdapter()
        run_dir = prepare(self.config, profile, adapter, adapter.parse_narrowing([], profile), options)
        return run_dir, (run_dir / "src" / script.SCRIPT_DIR / state.SNAPSHOT_DIR / "gomutants-cache.json")

    def test_kept_state_goes_into_the_snapshot(self):
        run_dir, placed = self.prepare("mutation")
        self.assertEqual(placed.read_bytes(), CACHE)
        plan = store.read_json(run_dir / "plan.json")
        self.assertEqual(plan["state"]["restored"], ["gomutants-cache.json"])

    def test_fresh_run_leaves_kept_state_out(self):
        run_dir, placed = self.prepare("mutation", fresh=True)
        self.assertFalse(placed.exists())
        plan = store.read_json(run_dir / "plan.json")
        self.assertEqual((plan["state"]["files"], plan["state"]["restored"]), (["gomutants-cache.json"], []))

    def test_profile_without_incremental_keeps_no_state(self):
        run_dir, placed = self.prepare("plain")
        self.assertFalse(placed.exists())
        self.assertEqual(store.read_json(run_dir / "plan.json")["state"]["files"], [])

    def runs(self):
        return set(self.config.runs_dir.iterdir()) if self.config.runs_dir.exists() else set()

    def refused(self, kind="plain", **options):
        before = self.runs()
        with self.assertRaises(ProgonError) as caught:
            self.prepare(kind, **options)
        self.assertEqual((caught.exception.stage, caught.exception.exit_code), ("config", EXIT_USAGE))
        self.assertEqual(self.runs(), before)  # nothing of the refused run is left
        return caught.exception.reason

    def test_the_configured_netrc_file_never_goes_into_the_snapshot(self):
        # The netrc goes to the VM as a secret only; a copy in the sources would bypass that, under any name.
        repo = self.directory / "repo"
        (repo / "secrets").mkdir()
        (repo / "secrets" / "ci.netrc").write_text("machine git.example login ci password tracked\n")
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "a tracked netrc")
        (repo / "credentials.netrc").write_text("machine git.example login me password untracked\n")
        (self.directory / "alias").symlink_to(repo, target_is_directory=True)
        outside = self.directory / "outside.netrc"
        outside.write_text("machine git.example login me password linked\n")
        os.link(outside, repo / "notes.txt")  # the same file under a name nobody would take for a netrc
        for netrc, name in ((repo / "credentials.netrc", "credentials.netrc"),
                            (repo / "secrets" / "ci.netrc", "secrets/ci.netrc"),
                            (self.directory / "alias" / "credentials.netrc", "credentials.netrc"),
                            (outside, "notes.txt")):
            with self.subTest(netrc=netrc):
                self.config.netrc_file = str(netrc)
                self.assertEqual(self.refused(), "run.netrc_file %s is the file %s of the source tree %s, so it would "
                                                 "be uploaded with the snapshot; move it out of the tree, or git-ignore "
                                                 "or exclude it" % (netrc, name, repo))
                # The early check of a run and of `progon check` finds the same file.
                profile = load_profile(self.profile_file, "plain")
                with self.assertRaises(ProgonError):
                    refuse_secret(profile.sources, secret_of(str(netrc), "run.netrc_file"))

    def test_a_netrc_file_the_snapshot_does_not_take_is_accepted(self):
        repo = self.directory / "repo"
        (repo / ".gitignore").write_text("ignored.netrc\n")
        secret = b"machine git.example login me password never-uploaded\n"
        for netrc in (repo / "ignored.netrc", self.directory / "outside.netrc"):
            with self.subTest(netrc=netrc):
                Path(netrc).write_bytes(secret)
                self.config.netrc_file = str(netrc)
                run_dir, _ = self.prepare("plain")
                uploaded = [p for p in (run_dir / "src").rglob("*") if p.is_file() and secret in p.read_bytes()]
                self.assertEqual(uploaded, [])

    def test_a_netrc_file_in_the_history_is_refused_with_git_history_only(self):
        repo = self.directory / "repo"
        (repo / "ci.netrc").write_text("machine git.example login ci password committed-once\n")
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "a netrc, by mistake")
        (repo / ".gitignore").write_text("ci.netrc\n")
        git(repo, "rm", "-q", "--cached", "ci.netrc")
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "ignore it")
        copy = self.directory / "copy.netrc"  # the committed content, outside the tree
        copy.write_bytes((repo / "ci.netrc").read_bytes())
        # New credentials at the committed path, now ignored: the snapshot does not take it, the bundle has the path.
        (repo / "ci.netrc").write_text("machine git.example login ci password rotated\n")
        self.config.netrc_file = str(repo / "ci.netrc")
        self.prepare("plain")
        self.assertIn("is in the git history of %s (git_history = true sends that history)" % repo.resolve(),
                      self.refused("history"))
        self.config.netrc_file = str(copy)  # the same content as a commit's blob: the bundle still holds it
        self.assertIn("has its content in the git history of %s" % repo.resolve(), self.refused("history"))
        other = self.directory / "other.netrc"
        other.write_text("machine git.example login ci password never-committed\n")
        self.config.netrc_file = str(other)
        run_dir, _ = self.prepare("history")
        self.assertTrue((run_dir / "src" / script.SCRIPT_DIR / "history.bundle").is_file())

    def test_kept_state_that_is_the_netrc_file_is_refused(self):
        # The kept state goes into the snapshot too: a state file that is the netrc (a hard link) must not.
        kept = state.directory(self.config.home, "demo", "mutation") / "gomutants-cache.json"
        netrc = self.directory / "outside.netrc"
        netrc.write_text("machine git.example login me password x\n")
        kept.unlink()
        os.link(netrc, kept)
        self.config.netrc_file = str(netrc)
        self.assertIn("is the kept state file %s" % kept, self.refused("mutation"))

    def test_a_netrc_file_whose_identity_cannot_be_read_is_a_configuration_error(self):
        with mock.patch("progon.snapshot.os.stat", side_effect=PermissionError(13, "Permission denied")):
            with self.assertRaises(ProgonError) as caught:
                secret_of(str(self.directory / "netrc"), "run.netrc_file")
        self.assertEqual((caught.exception.stage, caught.exception.reason),
                         ("config", "run.netrc_file %s cannot be checked: Permission denied" % (self.directory / "netrc")))
        self.assertIsNone(secret_of(str(self.directory / "missing"), "run.netrc_file"))  # nothing there to copy

    def test_content_only_in_the_trees_of_merge_commits_is_refused(self):
        # An "evil" merge adds the file, another removes it: no plain commit's diff shows the blob, the bundle has it.
        repo = self.directory / "repo"
        netrc = self.directory / "outside.netrc"
        netrc.write_text("machine git.example login ci password in-a-merge\n")
        git(repo, "branch", "-M", "main")
        for side in ("one", "two"):
            git(repo, "checkout", "-qb", side, "main")
            (repo / ("%s.txt" % side)).write_text(side)
            git(repo, "add", "-A")
            git(repo, "commit", "-qm", side)
        git(repo, "checkout", "-q", "main")
        git(repo, "merge", "-q", "--no-ff", "--no-commit", "one")
        (repo / "creds.txt").write_bytes(netrc.read_bytes())
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "merge one")
        git(repo, "merge", "-q", "--no-ff", "--no-commit", "two")
        git(repo, "rm", "-q", "creds.txt")
        git(repo, "commit", "-qm", "merge two")
        self.config.netrc_file = str(netrc)
        self.assertIn("has its content in the git history of %s" % repo.resolve(), self.refused("history"))

    def test_a_baseline_patch_named_through_a_symlink_is_copied_from_its_target(self):
        patch = self.directory / "change.patch"
        patch.write_text("--- a/go.mod\n+++ b/go.mod\n")
        (self.directory / "link.patch").symlink_to(patch)
        netrc = self.directory / "outside.netrc"
        netrc.write_text("machine git.example login me password x\n")
        (self.directory / "netrc-link.patch").symlink_to(netrc)
        self.config.netrc_file = str(netrc)
        run_dir, _ = self.prepare("plain", baseline_without=str(self.directory / "link.patch"))
        self.assertEqual((run_dir / "src" / script.SCRIPT_DIR / "baseline.patch").read_bytes(), patch.read_bytes())
        self.assertIn("is the --baseline-without patch",
                      self.refused(baseline_without=str(self.directory / "netrc-link.patch")))

    def test_since_checks_the_patch_it_sends_not_one_a_line_selection_replaces(self):
        # A base version of a deleted file has the netrc's content. gomutants with a line range gets a synthetic
        # patch made from the checked snapshot, so that run goes on; without the range the git patch, which carries
        # those bytes, would be sent, and the run is refused.
        from progon.cli import _resolve
        repo = self.directory / "repo"
        netrc = self.directory / "outside.netrc"
        netrc.write_text("machine git.example login me password in-the-base\n")
        (repo / "calc").mkdir()
        (repo / "calc" / "calc.go").write_text("package calc\n\nfunc A() int { return 1 }\n\n"
                                              "func B() int { return 2 }\n")
        (repo / "creds.txt").write_bytes(netrc.read_bytes())
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "base")
        git(repo, "branch", "-M", "main")
        git(repo, "checkout", "-qb", "work")
        (repo / "creds.txt").unlink()
        (repo / "calc" / "calc.go").write_text("package calc\n\nfunc A() int { return 10 }\n\n"
                                              "func B() int { return 20 }\n")
        self.config.netrc_file = str(netrc)
        options = {"since": "main", "profile": str(self.profile_file)}
        _, _, selection, _ = _resolve(self.config, "demo", "mutation", dict(options), ["calc/calc.go:3-3"])
        self.assertTrue(selection.get("lines"))
        with self.assertRaises(ProgonError) as caught:
            _resolve(self.config, "demo", "mutation", dict(options), [])
        self.assertEqual(caught.exception.exit_code, EXIT_USAGE)
        self.assertIn("has its content in creds.txt at the base of --since", caught.exception.reason)

    def test_the_netrc_file_as_the_baseline_patch_is_refused(self):
        netrc = self.directory / "outside.netrc"
        netrc.write_text("machine git.example login me password x\n")
        self.config.netrc_file = str(netrc)
        self.assertIn("is the --baseline-without patch", self.refused(baseline_without=str(netrc)))


@unittest.skipUnless(shutil.which("git"), "git is not installed in this environment")
class GitHistoryTest(unittest.TestCase):
    def test_bundle_restores_the_history_without_a_git_directory(self):
        from progon import orchestrate
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        repo = directory / "repo"
        repo.mkdir()
        git(repo, "init", "-q")
        (repo / "go.mod").write_text("module example.com/demo\n")
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "first")
        first = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
        (repo / "a.txt").write_text("a\n")
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "second")
        bundle = directory / "history.bundle"
        orchestrate.history_bundle(repo, bundle)
        scratch = directory / "scratch"
        scratch.mkdir()
        git(scratch, "init", "-q")
        git(scratch, "fetch", "-q", str(bundle), "HEAD")
        git(scratch, "merge-base", "--is-ancestor", first, "FETCH_HEAD")


class KeepStateTest(unittest.TestCase):
    def setUp(self):
        self.run_dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.run_dir)
        self.kept = self.run_dir / "home-state"
        self.kept.mkdir()
        (self.kept / "gomutants-cache.json").write_bytes(CACHE)
        progon = self.run_dir / "results" / "progon"
        (progon / "state").mkdir(parents=True)
        (progon / "state" / "gomutants-cache.json").write_bytes(b"cache rewritten by this run\n")
        self.plan = {"state": {"files": ["gomutants-cache.json"], "dir": str(self.kept),
                               "restored": ["gomutants-cache.json"], "fresh": False}}

    def report(self, test_status, with_report):
        (self.run_dir / "results" / "progon" / "stages.tsv").write_text(
            "test\tstart\t\t1\ntest\t%s\t0\t2\n" % test_status)
        report = model.new_report({"run_id": "demo-mutation-1", "project": "demo", "kind": "mutation"})
        if with_report:
            report["mutation"] = GomutantsAdapter().collect(FIXTURES / "gomutants", {}, {})[2]
        return report

    def test_finished_run_with_a_report_replaces_kept_state(self):
        report = self.report("done", with_report=True)
        _keep_state(report, self.run_dir, self.plan)
        self.assertEqual((self.kept / "gomutants-cache.json").read_bytes(), b"cache rewritten by this run\n")
        self.assertEqual(report["meta"]["state"], {"restored": ["gomutants-cache.json"],
                                                   "saved": ["gomutants-cache.json"]})

    def test_run_without_a_report_keeps_the_earlier_state(self):
        report = self.report("done", with_report=False)
        _keep_state(report, self.run_dir, self.plan)
        self.assertEqual((self.kept / "gomutants-cache.json").read_bytes(), CACHE)
        self.assertEqual(report["meta"]["state"]["saved"], [])

    def test_unfinished_test_stage_keeps_the_earlier_state(self):
        report = self.report("fail", with_report=True)
        _keep_state(report, self.run_dir, self.plan)
        self.assertEqual((self.kept / "gomutants-cache.json").read_bytes(), CACHE)


class Profile:
    workdir = "."
    cpu = 2
    memory_mib = 4096
    incremental = True

    def __init__(self, options):
        self.options = dict({"workers": None, "worker_memory_mib": 512, "args": [], "install": ""}, **options)


def command(fragment, program):
    """The argv of the line in `fragment` that runs `program`."""
    for line in fragment.splitlines():
        words = shlex.split(line.strip("{} ;"))
        if words and words[0].endswith(program):
            return words
    raise AssertionError("%s is not run by:\n%s" % (program, fragment))


class AdapterStateTest(unittest.TestCase):
    STATE = "/work/results/progon/state"

    def ctx(self, state_dir):
        profile = Profile({})
        return script.test_context(profile, "tool", script.Paths(), state_dir=state_dir)

    def test_gomutants_uses_the_kept_cache_or_none(self):
        adapter = GomutantsAdapter()
        profile = Profile({"version": "v0.7.3"})
        selection = {"targets": ["./..."], "since": None}
        with_state = command(adapter.test_fragment(profile, selection, self.ctx(self.STATE)), "gomutants")
        self.assertIn("--cache=%s/gomutants-cache.json" % self.STATE, with_state)
        without = command(adapter.test_fragment(profile, selection, self.ctx(None)), "gomutants")
        self.assertIn("--cache=off", without)

    def test_stryker_js_runs_incrementally_only_with_state(self):
        adapter = StrykerJsAdapter()
        profile = Profile({"command": ["npx", "--no-install", "stryker", "run"], "config": None, "report": "reports/mutation/mutation.json", "force": False})
        selection = {"targets": [], "since": None}
        argv = command(adapter.test_fragment(profile, selection, self.ctx(self.STATE)), "npx")
        index = argv.index("--incrementalFile")
        self.assertIn("--incremental", argv)
        self.assertEqual(argv[index + 1], self.STATE + "/stryker-incremental.json")
        argv = command(adapter.test_fragment(profile, selection, self.ctx(None)), "npx")
        self.assertNotIn("--incremental", argv)
        self.assertNotIn("--incrementalFile", argv)

    def test_stryker_js_drops_the_kept_survivors_before_a_run_that_reuses_state(self):
        adapter = StrykerJsAdapter()
        options = {"command": ["npx", "--no-install", "stryker", "run"], "config": None,
                   "report": "reports/mutation/mutation.json", "force": False}
        kept = adapter.test_fragment(Profile(options), {"targets": [], "since": None}, self.ctx(self.STATE))
        self.assertIn('node "$W/drop_survivors.js" %s/stryker-incremental.json' % self.STATE, kept)
        self.assertLess(kept.index("drop_survivors.js"), kept.index("npx"))
        for label, fragment in (
                ("no state", adapter.test_fragment(Profile(options), {"targets": [], "since": None}, self.ctx(None))),
                ("force", adapter.test_fragment(Profile(dict(options, force=True)), {"targets": [], "since": None},
                                                self.ctx(self.STATE)))):
            with self.subTest(label):
                self.assertNotIn("drop_survivors", fragment)

    @unittest.skipUnless(shutil.which("node"), "needs node")
    def test_the_filter_drops_survived_and_uncovered_mutants_and_keeps_the_rest(self):
        import json
        import subprocess
        import tempfile
        from importlib import resources
        path = Path(tempfile.mkdtemp()) / "inc.json"
        path.write_text(json.dumps({"files": {"a.js": {"mutants": [
            {"id": "1", "status": "Survived"}, {"id": "2", "status": "Killed"}, {"id": "3", "status": "NoCoverage"},
            {"id": "4", "status": "Timeout"}]}}}))
        script_file = Path(tempfile.mkdtemp()) / "drop.js"
        script_file.write_text(resources.files("progon.adapters").joinpath("stryker_js_drop_survivors.js").read_text())
        out = subprocess.run(["node", str(script_file), str(path)], capture_output=True, text=True, check=True).stdout
        self.assertIn("2 surviving mutant(s)", out)
        kept = json.loads(path.read_text())["files"]["a.js"]["mutants"]
        self.assertEqual([m["id"] for m in kept], ["2", "4"])


if __name__ == "__main__":
    unittest.main()
