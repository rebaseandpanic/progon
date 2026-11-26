"""Incremental state kept per (project, kind): into the next snapshot, and back after a run with a report.

The core treats a state file as opaque bytes, so the files here are plain
bytes; the mutation report is the real gomutants report of tests/samples/go-mutation.
"""

import shlex
import shutil
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

from progon import model, script, state, store
from progon.adapters.gomutants import GomutantsAdapter
from progon.adapters.stryker_js import StrykerJsAdapter
from progon.config import Config
from progon.orchestrate import _keep_state, prepare
from progon.profile import load_profile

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
